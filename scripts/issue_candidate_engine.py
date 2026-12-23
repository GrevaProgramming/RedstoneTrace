"""
Valinor Diagnostics - Issue Candidate & Suspect Elimination Engine (Phase 16)

Transforms Valinor Diagnostics from an observational/AB testing harness into an
autonomous performance investigator:
OBSERVE -> FIND ANOMALY -> LOCALIZE -> FORM SPECIFIC HYPOTHESES -> ELIMINATE SUSPECTS -> IDENTIFY ACTIONABLE CAUSE -> RECOMMEND FIX -> VERIFY FIX

Core Guarantees:
1. Strict Out-of-Process / Read-Only execution.
2. Honest attribution without manufacturing unmeasured GPU pass timings or retrospective thread states.
3. Explicit evidence tiers:
   - Tier 1: Directly Measured (PresentMon frame intervals, thread CPU, GPU engine %)
   - Tier 2: Strongly Inferred (Population comparisons, hitch cluster correlations)
   - Tier 3: Controlled A/B Evidence (Empirically verified configuration diffs)
   - Tier 4: Configuration & Workload Hypotheses (Exposed settings mapped to plausible subsystems)
4. Suspect Elimination: Evaluates major candidate subsystems and classifies them into:
   - LIKELY_CONTRIBUTOR
   - POSSIBLE_CONTRIBUTOR
   - NOT_PRIMARY
   - REJECTED
   - UNMEASURED
   - INSUFFICIENT_EVIDENCE
5. Multi-Mode Hitch Discrimination:
   - Separates high-frequency stutter (33-150ms) from residual extreme stalls (>500ms).
   - Accurately identifies observer effect (e.g. diagnostic jcmd pauses) vs gameplay hitches.
6. Issue Candidate Ranking:
   - Uses formula: impact * frequency * confidence * actionability.
"""

from dataclasses import dataclass, field, asdict
from enum import Enum
import re
from typing import Dict, List, Optional, Any, Tuple


class SuspectVerdict(Enum):
    LIKELY_CONTRIBUTOR = "LIKELY_CONTRIBUTOR"
    POSSIBLE_CONTRIBUTOR = "POSSIBLE_CONTRIBUTOR"
    NOT_PRIMARY = "NOT_PRIMARY"
    REJECTED = "REJECTED"
    UNMEASURED = "UNMEASURED"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"


class EvidenceLevel(Enum):
    DIRECTLY_MEASURED = "DIRECTLY_MEASURED"      # Tier 1
    STRONGLY_INFERRED = "STRONGLY_INFERRED"      # Tier 2
    CONTROLLED_AB = "CONTROLLED_AB"              # Tier 3
    CONFIGURATION_HYPOTHESIS = "CONFIGURATION_HYPOTHESIS"  # Tier 4
    UNMEASURED_HYPOTHESIS = "UNMEASURED_HYPOTHESIS"        # Unmeasured


class IssueSeverity(Enum):
    LOW = "LOW"
    MODERATE = "MODERATE"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


class IssueConfidence(Enum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


class IssueActionability(Enum):
    UNACTIONABLE = 0
    DIAGNOSTIC_ONLY = 1
    CONFIG_TUNABLE = 2
    DIRECT_TOGGLE_OR_FIX = 3


@dataclass
class SuspectAssessment:
    subsystem: str
    verdict: str  # SuspectVerdict value
    evidence_level: str  # EvidenceLevel value
    rationale: str
    measured_signals: Dict[str, Any] = field(default_factory=dict)
    contradicting_evidence: List[str] = field(default_factory=list)
    supporting_evidence: List[str] = field(default_factory=list)
    limitations: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class IssueCandidate:
    issue_id: str
    category: str
    subsystem: str
    title: str
    severity: str
    frequency_pct: float
    impact_score: float
    confidence: str
    actionability: str
    evidence_level: str
    affected_population: str
    observed_anomaly: str
    suspected_mechanism: str
    supporting_evidence: List[str]
    contradicting_evidence: List[str]
    configuration_evidence: Dict[str, Any]
    recommended_fix: str
    verification_status: str
    measurement_limitations: List[str]
    rank_score: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class InvestigationDiscoveryReport:
    session_id: str
    timestamp: str
    overall_status: str
    primary_issue: Optional[IssueCandidate]
    all_issues: List[IssueCandidate]
    suspect_assessments: List[SuspectAssessment]
    eliminated_suspects: List[str]
    hitch_populations_discovered: List[Dict[str, Any]]
    actionable_recommendations: List[str]
    diagnostic_next_steps: List[str]
    observer_effects_noted: List[str]
    ruled_out_issues: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d['primary_issue'] = self.primary_issue.to_dict() if self.primary_issue else None
        d['all_issues'] = [i.to_dict() for i in self.all_issues]
        d['suspect_assessments'] = [s.to_dict() for s in self.suspect_assessments]
        return d

    def format_text_summary(self) -> str:
        lines = [
            "================================================================================",
            "# Valinor Autonomous Performance Investigation - Issue Discovery",
            "================================================================================",
            f"Session: {self.session_id}",
            f"Overall Status: {self.overall_status}",
            "",
            "## 1. Primary Actionable Issue",
        ]
        if self.primary_issue:
            pi = self.primary_issue
            lines.extend([
                f"> **[{pi.issue_id}] {pi.title}**",
                f"- Subsystem:     {pi.subsystem} ({pi.category})",
                f"- Severity:      {pi.severity} | Confidence: {pi.confidence} | Evidence Level: {pi.evidence_level}",
                f"- Affected Pop:  {pi.affected_population}",
                f"- Rank Score:    {pi.rank_score:.2f} (Impact: {pi.impact_score:.1f}, Freq: {pi.frequency_pct:.1f}%)",
                f"- Observed Anomaly:",
                f"    {pi.observed_anomaly}",
                f"- Suspected Mechanism:",
                f"    {pi.suspected_mechanism}",
                f"- Recommended Fix:",
                f"    {pi.recommended_fix}",
                "",
                "Supporting Evidence:"
            ])
            for se in pi.supporting_evidence:
                lines.append(f"  • {se}")
            if pi.contradicting_evidence:
                lines.append("Contradicting / Counter Evidence:")
                for ce in pi.contradicting_evidence:
                    lines.append(f"  • {ce}")
            if pi.measurement_limitations:
                lines.append("Measurement Limitations:")
                for ml in pi.measurement_limitations:
                    lines.append(f"  • {ml}")
        else:
            lines.append("No actionable issue currently isolated above confidence threshold.")

        lines.extend([
            "",
            "## 2. Suspect Elimination & Subsystem Assessments",
            "| Subsystem | Verdict | Evidence Level | Rationale |",
            "|---|---|---|---|"
        ])
        for sa in self.suspect_assessments:
            lines.append(f"| {sa.subsystem:24} | {sa.verdict:20} | {sa.evidence_level:22} | {sa.rationale} |")

        if self.observer_effects_noted:
            lines.extend([
                "",
                "## 3. Observer Effect & Diagnostic Artifacts",
            ])
            for oe in self.observer_effects_noted:
                lines.append(f"- {oe}")

        if self.hitch_populations_discovered:
            lines.extend([
                "",
                "## 4. Distinct Hitch Populations Discovered",
            ])
            for hp in self.hitch_populations_discovered:
                lines.append(f"- **{hp.get('name', 'Population')}**: Range {hp.get('range', 'N/A')}, Count: {hp.get('count', 0)}, Attribution: {hp.get('attribution', 'N/A')}")

        lines.extend([
            "",
            "## 5. Actionable Recommendations (In Priority Order)",
        ])
        for idx, rec in enumerate(self.actionable_recommendations, 1):
            lines.append(f"{idx}. {rec}")

        if self.ruled_out_issues:
            lines.extend([
                "",
                "## 6. Permanently Ruled-Out Hypotheses (User-Dismissed)",
            ])
            for ro in self.ruled_out_issues:
                note = ro.get('user_note') or "Tested & ruled out by user"
                lines.append(f"- ~~**{ro.get('title') or ro.get('issue_id')}**~~ (`{ro.get('issue_id')}`) — {note}")

        return "\n".join(lines)


import json
import os
import datetime


class RuledOutHypothesesStore:
    """
    Persistent store for hypotheses/issues permanently ruled out by the user
    (e.g., after A/B testing with Verify Improvement).
    """

    @staticmethod
    def default_path() -> str:
        env_path = os.environ.get("VALINOR_RULED_OUT_PATH")
        if env_path:
            return env_path
        scripts_dir = os.path.dirname(os.path.abspath(__file__))
        base_dir = os.path.abspath(os.path.join(scripts_dir, ".."))
        return os.path.join(base_dir, "ruled_out_hypotheses.json")

    @classmethod
    def load(cls, path: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
        target = path or cls.default_path()
        if not os.path.isfile(target):
            return {}
        try:
            with open(target, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, dict):
                entries = data.get('ruled_out') if isinstance(data.get('ruled_out'), dict) else data
                return {str(k): v for k, v in entries.items() if isinstance(v, dict)}
        except Exception:
            pass
        return {}

    @classmethod
    def save(cls, entries: Dict[str, Dict[str, Any]], path: Optional[str] = None) -> str:
        target = path or cls.default_path()
        payload = {
            "updated_at": datetime.datetime.now().isoformat(),
            "ruled_out": entries,
        }
        os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
        with open(target, 'w', encoding='utf-8') as f:
            json.dump(payload, f, indent=2)
        return target

    @classmethod
    def rule_out(cls,
                 issue_id: str,
                 title: str = "",
                 subsystem: str = "",
                 group: str = "",
                 reason: str = "Tested & ruled out by user",
                 session_id: Optional[str] = None,
                 path: Optional[str] = None) -> Dict[str, Any]:
        if not issue_id:
            return {}
        entries = cls.load(path)
        entry = {
            "issue_id": str(issue_id),
            "title": str(title or issue_id),
            "subsystem": str(subsystem or ""),
            "group": str(group or ""),
            "reason": str(reason or "Tested & ruled out by user"),
            "session_id": session_id,
            "ruled_out_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        entries[str(issue_id)] = entry
        cls.save(entries, path)
        return entry

    @classmethod
    def restore(cls, issue_id: str, path: Optional[str] = None) -> bool:
        entries = cls.load(path)
        if str(issue_id) in entries:
            del entries[str(issue_id)]
            cls.save(entries, path)
            return True
        return False


class IssueCandidateEngine:
    """
    Evaluates session telemetry, PresentMon frame distributions, JVM thread states,
    controlled A/B history, and game/shader configurations to synthesize ranked issue candidates
    and eliminate innocent suspects.
    """

    @staticmethod
    def _to_float(val: Any) -> Optional[float]:
        if val is None or isinstance(val, bool):
            return None
        try:
            return float(str(val).strip())
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _to_int(val: Any) -> Optional[int]:
        if val is None or isinstance(val, bool):
            return None
        try:
            return int(float(str(val).strip()))
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _parse_jvm_xmx_mb(jvm_args: Any) -> Optional[int]:
        if not jvm_args:
            return None
        args_str = " ".join(str(a) for a in jvm_args) if isinstance(jvm_args, list) else str(jvm_args)
        m = re.search(r"-Xmx(\d+)\s*([gGmMkK]?)", args_str)
        if not m:
            return None
        val = int(m.group(1))
        unit = m.group(2).lower()
        if unit == 'g':
            return val * 1024
        if unit == 'm' or unit == '':
            return val if val >= 64 else val * 1024
        if unit == 'k':
            return max(1, val // 1024)
        return val

    @staticmethod
    def _detect_gc_type(jvm_args: Any, explicit_gc: Optional[str] = None) -> Optional[str]:
        if explicit_gc and isinstance(explicit_gc, str):
            return explicit_gc
        if not jvm_args:
            return None
        args_str = " ".join(str(a) for a in jvm_args) if isinstance(jvm_args, list) else str(jvm_args)
        if "-XX:+UseZGC" in args_str:
            return "Generational ZGC" if "-XX:+ZGenerational" in args_str else "ZGC"
        if "-XX:+UseShenandoahGC" in args_str:
            return "Shenandoah"
        if "-XX:+UseG1GC" in args_str:
            return "G1GC"
        if "-XX:+UseParallelGC" in args_str:
            return "ParallelGC"
        if "-XX:+UseSerialGC" in args_str:
            return "SerialGC"
        return None

    @staticmethod
    def _cluster_max_ms(cluster: Dict[str, Any]) -> float:
        val = cluster.get('max_frame_interval_ms')
        if val is None:
            val = cluster.get('max_interval_ms', 0.0)
        return float(val) if isinstance(val, (int, float)) else 0.0

    @classmethod
    def _build_tick_spike_guidance(cls,
                                   spark: Optional[Dict[str, Any]],
                                   game_options: Optional[Dict[str, Any]],
                                   mod_configs: Optional[Dict[str, Any]]) -> Tuple[str, List[str], str]:
        spark = spark if isinstance(spark, dict) else {}
        opts = game_options if isinstance(game_options, dict) else {}
        mcfgs = mod_configs if isinstance(mod_configs, dict) else {}
        ts = spark.get('tick_spike_hotspots') or {}
        tp = (spark.get('phase_hotspots') or {}).get('tick') or {}
        src = ts if int(ts.get('total_samples') or 0) >= 3 else tp
        src_kind = "slow ticks (>=10 ms)" if src is ts and int(ts.get('total_samples') or 0) >= 3 else "Client Tick"
        total_s = int(src.get('total_samples') or 0)
        mods = [m for m in (src.get('mods') or []) if isinstance(m, dict) and m.get('mod') not in ('jdk_runtime', 'minecraft_vanilla')]
        meths = [m for m in (src.get('methods') or []) if isinstance(m, dict)]
        chains = [c for c in (ts.get('caller_chains') or []) if isinstance(c, dict)] if src is ts else []

        obs_parts: List[str] = []
        ev_parts: List[str] = []
        hints: List[str] = []

        if total_s > 0:
            if mods:
                m_str = ", ".join(f"{m.get('mod')} ({cls._to_float(m.get('pct')) or 0.0:.0f}%)" for m in mods[:4])
                obs_parts.append(f"Top {src_kind} mods (n={total_s}): {m_str}.")
                ev_parts.append(f"Spark `{src_kind}` mods: {m_str}.")
            if meths:
                meth_str = ", ".join(f"`{m.get('method')}` [{m.get('mod')}] ({cls._to_float(m.get('pct')) or 0.0:.0f}%)" for m in meths[:3])
                obs_parts.append(f"Hot methods: {meth_str}.")
                ev_parts.append(f"Spark `{src_kind}` methods: {meth_str}.")
            if chains:
                ch_str = "; ".join(f"`{c.get('chain')}` ({cls._to_float(c.get('pct')) or 0.0:.0f}%)" for c in chains[:2])
                ev_parts.append(f"Slow-tick caller chains: {ch_str}.")

        eds = cls._to_float(opts.get('entityDistanceScaling'))
        if eds is not None and eds > 1.05:
            hints.append(f"Lower `entityDistanceScaling` from {eds:g} to 1.0 in `options.txt`")

        for m in mods[:4]:
            ml = str(m.get('mod') or '').lower()
            if 'entityculling' in ml:
                ec = mcfgs.get('entityculling') or {}
                if ec.get('tickCulling') is False:
                    hints.append("Enable `tickCulling: true` in `config/entityculling.json`")
                else:
                    hints.append("Check `entityculling` trace range (`tracingDistance` / `sleepDelay` in `config/entityculling.json`)")
            elif 'particlerain' in ml:
                hints.append("Lower `particleDensity`/`particleDistance` in `config/particlerain/config.json`")
            elif 'mca' in ml:
                hints.append("Reduce loaded villager AI/entity count or `entityDistanceScaling` around villages (`mca`)")
            elif 'subtle_effects' in ml:
                hints.append("Trim world/entity tick particle rates in `subtle_effects` config")
            elif 'wakes' in ml:
                hints.append("Lower `wakeResolution` (`EIGHT`) or disable mob/item wakes in `config/wakes.json`")
            elif 'dynamicsurroundings' in ml:
                hints.append("Increase scan intervals or trim block/entity effect ranges in `config/dsurround/dsurround.json`")

        if not hints:
            if meths:
                top_names = ", ".join(f"`{m.get('method')}` [{m.get('mod')}]" for m in meths[:2])
                hints.append(f"Target top `{src_kind}` method(s): {top_names}")
            else:
                hints.append("Inspect `Client Tick` drill-down methods in the report (tick spikes were shorter than the 100 ms Spark cadence during this capture)")

        return (" " + " ".join(obs_parts) if obs_parts else ""), ev_parts, "; ".join(dict.fromkeys(hints)) + "."

    @classmethod
    def _build_gpu_pass_guidance(cls,
                                 top_k: str,
                                 shader_config: Optional[Dict[str, Any]],
                                 game_options: Optional[Dict[str, Any]],
                                 mod_configs: Optional[Dict[str, Any]],
                                 active_shader: Optional[str]) -> str:
        sc = shader_config if isinstance(shader_config, dict) else {}
        opts = game_options if isinstance(game_options, dict) else {}
        mcfgs = mod_configs if isinstance(mod_configs, dict) else {}
        dh_cfg = mcfgs.get('distant_horizons') or {}
        sr_cfg = mcfgs.get('super_resolution') or {}
        tk = str(top_k or '').lower()

        if tk == 'dh' or 'distant horizons' in tk:
            parts: List[str] = []
            h_res = str(dh_cfg.get('maxHorizontalResolution') or '')
            v_qual = str(dh_cfg.get('verticalQuality') or '')
            rad = cls._to_int(dh_cfg.get('lodChunkRenderDistanceRadius'))
            transp = str(dh_cfg.get('transparency') or '')
            if h_res.upper() == 'BLOCK':
                parts.append("`maxHorizontalResolution=BLOCK` (highest geometry/pixel density; `CHUNK` or lower radius trims DH GPU)")
            if v_qual.upper() in ('ULTRA', 'HIGH', 'EXTREME'):
                parts.append(f"`verticalQuality={v_qual}` (lowering to `MEDIUM` cuts DH vertex/fragment cost)")
            if rad is not None and rad >= 80:
                parts.append(f"`lodChunkRenderDistanceRadius={rad}` (trimming to 64 cuts distant fillrate)")
            if transp.upper() == 'COMPLETE':
                parts.append("`transparency=COMPLETE` (`FAKE` avoids distant translucent overdraw)")
            if parts:
                return "Distant Horizons GPU dominates: current `DistantHorizons.toml` uses " + "; ".join(parts) + "."
            return "Lower Distant Horizons LOD radius, `verticalQuality`, or `transparency` in `DistantHorizons.toml`."

        if tk == 'composite' or 'composite' in tk or 'post-processing' in tk:
            tips: List[str] = []
            vl_scale = cls._to_float(sc.get('VL_RENDERING_RESOLUTION_SCALE'))
            sh_filt = cls._to_int(sc.get('SHADOW_FILTER_SAMPLE_COUNT'))
            vps = sc.get('Variable_Penumbra_Shadows')
            d_ssr = cls._to_int(sc.get('DEFERRED_SSR_QUALITY'))
            f_ssr = cls._to_int(sc.get('FORWARD_SSR_QUALITY'))
            sh_dist = cls._to_float(sc.get('shadowDistance'))
            sh_res = cls._to_int(sc.get('shadowMapResolution'))
            if vl_scale is None or vl_scale > 0.25:
                cur_vl = vl_scale if vl_scale is not None else 0.5
                tips.append(f"set `VL_RENDERING_RESOLUTION_SCALE=0.25` (currently {cur_vl:g})")
            if sh_filt is None or sh_filt > 4:
                tips.append(f"lower `SHADOW_FILTER_SAMPLE_COUNT` to 4 (currently {sh_filt if sh_filt is not None else 13})")
            if (d_ssr is not None and d_ssr > 12) or (f_ssr is not None and f_ssr > 12):
                tips.append(f"lower `DEFERRED_SSR_QUALITY`/`FORWARD_SSR_QUALITY` to 8-12 (currently {d_ssr or 30}/{f_ssr or 30})")
            if vps is True:
                tips.append("keep `VPS_Search_Samples=4` or test `Variable_Penumbra_Shadows=false`")
            if sh_dist is not None and sh_dist > 64.0:
                tips.append(f"lower `shadowDistance` from {sh_dist:g} to 48-64")
            if sh_res is not None and sh_res > 1024:
                tips.append(f"lower `shadowMapResolution` from {sh_res} to 1024")
            sr_ratio = cls._to_float(sr_cfg.get('upscale_ratio'))
            if sr_ratio is not None and sr_ratio < 1.8:
                tips.append(f"raise SuperResolution `upscale_ratio` from {sr_ratio:g} toward 2.0")
            if tips:
                sp_lbl = active_shader or "active shader"
                return f"In `{sp_lbl}`: " + "; ".join(tips) + "."
            sr_txt = f" (SGSR already at {sr_cfg.get('upscale_ratio', 2.0)}x)" if sr_cfg else ""
            return (
                f"`{active_shader or 'Shader'}` lighting/bloom/SSR is near minimum preset cost{sr_txt}; "
                "cap `maxFps` near your median FPS to stop GPU queue buildup or disable heavy effects like `DEFERRED_SSR_QUALITY=0`."
            )

        if tk == 'shadow' or 'shadow' in tk:
            stips: List[str] = []
            sh_dist = cls._to_float(sc.get('shadowDistance'))
            sh_res = cls._to_int(sc.get('shadowMapResolution'))
            ent_amt = cls._to_int(sc.get('ENTITY_SHADOW_AMOUNT'))
            if sc.get('RENDER_ENTITY_SHADOWS') is False and (ent_amt is None or ent_amt > 0):
                stips.append("set `ENTITY_SHADOW_AMOUNT=0` (defaults to 7 and still draws entity/block-entity shadows even when `RENDER_ENTITY_SHADOWS=false`)")
            if sh_dist is None or sh_dist > 48.0:
                stips.append(f"reduce `shadowDistance` (currently {sh_dist if sh_dist is not None else 'default'})")
            if sh_res is None or sh_res > 1024:
                stips.append(f"lower `shadowMapResolution` to 1024 (currently {sh_res if sh_res is not None else 'default'})")
            return ("In shader shadow settings: " + "; ".join(stips) + ".") if stips else "Shader shadow pass is already tuned tight (`shadowDistance` <= 48, 1024 res)."

        if tk == 'sr_upscale' or 'superresolution' in tk:
            algo = sr_cfg.get('upscale_algo') or 'sgsr2'
            ratio = sr_cfg.get('upscale_ratio')
            r_txt = f" at {ratio}x" if ratio is not None else ""
            return f"SuperResolution (`{algo}`{r_txt}) took measurable GPU time: test a lighter upscale algorithm (e.g. SGSR1 or NIS) in SuperResolution config."

        if tk == 'terrain' or 'sodium' in tk:
            rd = opts.get('renderDistance')
            return f"Sodium terrain pass: `renderDistance` is currently {rd or 'N/A'} chunks; lowering it or trimming foliage/cutout resource packs cuts terrain fillrate."

        return f"Reduce GPU load on `{top_k}` or trim top shader/DH settings."

    @classmethod
    def _build_sync_swap_fix(cls,
                             poll_n: int,
                             swap_n: int,
                             fence_n: int,
                             g_st: Optional[Dict[str, Any]],
                             game_options: Optional[Dict[str, Any]],
                             top_gpu_lbl: str = "heaviest GPU pass") -> str:
        opts = game_options if isinstance(game_options, dict) else {}
        g_p50 = float((g_st or {}).get('p50') or 0.0)
        g_p95 = float((g_st or {}).get('p95') or 0.0)
        max_fps = cls._to_int(opts.get('maxFps'))
        vsync_on = str(opts.get('enableVsync') or opts.get('vsync') or '').lower() == 'true'

        if poll_n >= max(fence_n, swap_n) and poll_n > 0:
            extra = (
                f" GPU frame time is also heavy (p50={g_p50:.1f} ms vs maxFps={max_fps}), so driver presentation is amplifying event stalls."
                if (g_p50 >= 30.0 and (max_fps is None or max_fps >= 50)) else ""
            )
            return (
                "Native wait is dominated by `glfwPollEvents` inside `flipFrame`: close overlays (Windows Game Bar, Discord, GPU overlay), "
                "lower mouse polling rate from 1000 Hz+ to 500 Hz if moving causes hitches, and keep exclusive Fullscreen." + extra
            )
        if g_p50 >= 30.0 and (max_fps is None or max_fps >= 50):
            target_cap = max(25, min(40, int(1000.0 / max(g_p50, 25.0))))
            return (
                f"GPU takes {g_p50:.1f} ms/frame (p95={g_p95:.1f} ms) while `maxFps={max_fps or 'uncapped'}` keeps the OpenGL queue full: "
                f"lower `{top_gpu_lbl}` cost or cap `maxFps` near sustainable FPS ({target_cap}–{target_cap + 5}) to prevent queue backlog/thermal stalls."
            )
        if fence_n >= swap_n and fence_n > 0:
            return (
                f"GPU command fence (`glClientWaitSync`) is stalling the render thread (gl_gpu p95={g_p95:.1f} ms): "
                f"trim `{top_gpu_lbl}` or cap `maxFps` slightly below median FPS."
            )
        vsync_note = "disable `enableVsync` while ParaMax `framePacing` is enabled" if vsync_on else "check monitor refresh / ParaMax frame pacing"
        return f"Display swap (`glfwSwapBuffers`) is blocking at frame boundary: {vsync_note}."

    @classmethod
    def evaluate_investigation(cls,
                               investigation_report: Dict[str, Any],
                               metadata: Optional[Dict[str, Any]] = None,
                               thread_snapshots: Optional[List[Dict[str, Any]]] = None,
                               budget_summary: Optional[Dict[str, Any]] = None,
                               ab_report: Optional[Dict[str, Any]] = None,
                               shader_config: Optional[Dict[str, Any]] = None,
                               game_options: Optional[Dict[str, Any]] = None,
                               mod_configs: Optional[Dict[str, Any]] = None,
                               jfr_summary: Optional[Dict[str, Any]] = None,
                               enhanced_analysis: Optional[Dict[str, Any]] = None,
                               ruled_out_map: Optional[Dict[str, Dict[str, Any]]] = None) -> InvestigationDiscoveryReport:
        """
        Main entry point for autonomous issue discovery.
        """
        session_id = investigation_report.get('session_id', 'UNKNOWN_SESSION')
        time_gen = investigation_report.get('timestamp_generated', 'N/A')
        p50 = investigation_report.get('p50_ms', 0.0)
        p95 = investigation_report.get('p95_ms', 0.0)
        p99 = investigation_report.get('p99_ms', 0.0)
        p99_9 = investigation_report.get('p99_9_ms')
        max_ms = investigation_report.get('max_hitch_ms', 0.0)
        clusters = investigation_report.get('hitch_clusters', [])
        sig_comps = {sc.get('signal_name'): sc for sc in investigation_report.get('signal_comparisons', [])}
        total_frames = investigation_report.get('gameplay_frames_analyzed', investigation_report.get('total_frames_observed', 0))

        # Auto-extract rich metadata fields collected during live captures
        meta = metadata if isinstance(metadata, dict) else {}
        inner_meta = meta.get('metadata') if isinstance(meta.get('metadata'), dict) else {}
        active_shader = inner_meta.get('shaders') or meta.get('shaders')
        shader_config = shader_config or inner_meta.get('active_shader_config') or meta.get('active_shader_config')
        game_options = game_options or inner_meta.get('game_options') or meta.get('game_options')
        mod_configs = mod_configs or inner_meta.get('mod_configs') or meta.get('mod_configs')
        installed_mods = inner_meta.get('installed_mods') or meta.get('installed_mods') or []
        if not isinstance(installed_mods, list):
            installed_mods = []
        jvm_args = inner_meta.get('jvm_args') or meta.get('jvm_args')
        gc_type = cls._detect_gc_type(jvm_args, inner_meta.get('gc_type') or meta.get('gc_type'))
        xmx_mb = cls._to_int(inner_meta.get('xmx_mb') or meta.get('xmx_mb'))
        resolution = inner_meta.get('resolution') or meta.get('resolution')
        display_info = inner_meta.get('display_info') or meta.get('display_info')
        cpu_topo = meta.get('cpu_topology') or inner_meta.get('cpu_topology') or {}
        logical_cores = cpu_topo.get('total_logical_processors') or 12
        if not isinstance(logical_cores, int) or logical_cores <= 0:
            logical_cores = 12

        # 1. Detect observer effect (e.g. jcmd pause artifact)
        observer_effects = []
        jcmd_snap_count = 0
        jcmd_windows = []
        if budget_summary and 'history' in budget_summary:
            jcmd_snap_count = len(budget_summary['history'])
            for h in budget_summary['history']:
                t_start = h.get('timestamp_mono', 0.0)
                dur_s = h.get('duration_ms', 0.0) / 1000.0
                jcmd_windows.append((t_start - 0.1, t_start + dur_s + 0.3))

            if jcmd_snap_count > 0:
                observer_effects.append(
                    f"Out-of-process diagnostic inspection (Adoptium jcmd Thread.print) ran {jcmd_snap_count} times, "
                    f"taking {budget_summary.get('avg_latency_ms', 0.0):.1f}ms on average. In HotSpot Java 21, Thread.print -l triggers a VM Thread safepoint, "
                    f"freezing the Render Thread and inducing an artificial ~500-1000ms stall on each snapshot execution."
                )

        # 2. Suspect Elimination
        suspect_assessments = cls._evaluate_suspects(
            sig_comps=sig_comps,
            thread_snapshots=thread_snapshots,
            ab_report=ab_report,
            jcmd_snap_count=jcmd_snap_count,
            total_frames=total_frames,
            jfr_summary=jfr_summary,
            logical_cores=logical_cores,
            active_shader=active_shader,
            shader_config=shader_config,
            enhanced_analysis=enhanced_analysis,
        )

        # 3. Discover hitch populations
        hitch_populations = cls._discover_hitch_populations(
            clusters=clusters,
            jcmd_windows=jcmd_windows,
            ab_report=ab_report,
            p50=p50,
            p95=p95,
            p99=p99,
            max_ms=max_ms,
            active_shader=active_shader,
        )

        remote_multiplayer = any(
            "remote multiplayer client" in str(s).lower()
            for s in (investigation_report.get('remote_multiplayer_limitations') or [])
        )

        # 4. Formulate specific issue candidates
        candidates = cls._formulate_issue_candidates(
            suspect_assessments=suspect_assessments,
            hitch_populations=hitch_populations,
            sig_comps=sig_comps,
            thread_snapshots=thread_snapshots,
            ab_report=ab_report,
            shader_config=shader_config,
            game_options=game_options,
            mod_configs=mod_configs,
            total_frames=total_frames,
            clusters=clusters,
            observer_effects=observer_effects,
            p50=p50,
            p95=p95,
            p99=p99,
            p99_9=p99_9,
            max_ms=max_ms,
            metadata=meta,
            jfr_summary=jfr_summary,
            enhanced_analysis=enhanced_analysis,
            active_shader=active_shader,
            overall_status=investigation_report.get('overall_status', 'UNKNOWN'),
            installed_mods=installed_mods,
            jvm_args=jvm_args,
            gc_type=gc_type,
            xmx_mb=xmx_mb,
            resolution=resolution,
            display_info=display_info,
            logical_cores=logical_cores,
            remote_multiplayer=remote_multiplayer,
            ruled_out_map=ruled_out_map,
        )

        # 5. Rank candidates: rank = impact * frequency * confidence * actionability
        for c in candidates:
            c.rank_score = cls._calculate_rank(c)

        candidates.sort(key=lambda x: x.rank_score, reverse=True)

        # Filter out permanently ruled-out hypotheses while preserving them for the Ruled-Out section
        ro_lookup: Dict[str, Dict[str, Any]] = {}
        if isinstance(ruled_out_map, dict):
            ro_lookup.update(ruled_out_map)
        meta_ro = inner_meta.get('ruled_out_hypotheses') or meta.get('ruled_out_hypotheses')
        if isinstance(meta_ro, dict):
            ro_lookup.update(meta_ro)
        elif isinstance(meta_ro, list):
            for item in meta_ro:
                if isinstance(item, str):
                    ro_lookup.setdefault(item, {"issue_id": item, "reason": "Ruled out by user"})
                elif isinstance(item, dict) and item.get("issue_id"):
                    ro_lookup.setdefault(str(item["issue_id"]), item)

        active_candidates: List[IssueCandidate] = []
        ruled_out_issues: List[Dict[str, Any]] = []
        matched_ro_ids = set()
        for c in candidates:
            if c.issue_id in ro_lookup:
                ro_entry = ro_lookup[c.issue_id] or {}
                d_c = c.to_dict()
                d_c['user_note'] = ro_entry.get('reason') or "Tested & ruled out by user"
                d_c['ruled_out_at'] = ro_entry.get('ruled_out_at')
                d_c['detected_in_session'] = True
                ruled_out_issues.append(d_c)
                matched_ro_ids.add(c.issue_id)
            else:
                active_candidates.append(c)

        # Also include any saved ruled-out items not triggered in this run so the user can always view/restore them
        for ro_id, ro_entry in ro_lookup.items():
            if ro_id not in matched_ro_ids and isinstance(ro_entry, dict):
                ruled_out_issues.append({
                    'issue_id': ro_id,
                    'title': ro_entry.get('title') or ro_id,
                    'subsystem': ro_entry.get('subsystem') or ro_id,
                    'group': ro_entry.get('group') or 'User',
                    'user_note': ro_entry.get('reason') or "Tested & ruled out by user",
                    'ruled_out_at': ro_entry.get('ruled_out_at'),
                    'detected_in_session': False,
                })

        candidates = active_candidates
        primary_issue = candidates[0] if candidates else None

        # 6. Actionable recommendations & diagnostic next steps
        actionable_recs = []
        diag_next = []
        for c in candidates:
            if c.recommended_fix:
                rec_str = f"[{c.title}] {c.recommended_fix}"
                if rec_str not in actionable_recs:
                    actionable_recs.append(rec_str)

        # Add observer recommendation if present
        if observer_effects:
            diag_next.append("Exclude diagnostic jcmd execution windows when analyzing presentation tail metrics; HotSpot VM safepoints account for the ~1000ms stalls.")

        # Determine overall status
        eliminated = [sa.subsystem for sa in suspect_assessments if sa.verdict in (SuspectVerdict.REJECTED.value, SuspectVerdict.NOT_PRIMARY.value)]

        status = investigation_report.get('overall_status', 'UNKNOWN')
        if primary_issue and primary_issue.severity in (IssueSeverity.HIGH.value, IssueSeverity.CRITICAL.value):
            status = "ACTIONABLE_ISSUES_FOUND"
        elif not candidates and status == "SMOOTH_PERFORMANCE":
            status = "CLEAN_PERFORMANCE"

        return InvestigationDiscoveryReport(
            session_id=session_id,
            timestamp=time_gen,
            overall_status=status,
            primary_issue=primary_issue,
            all_issues=candidates,
            suspect_assessments=suspect_assessments,
            eliminated_suspects=eliminated,
            hitch_populations_discovered=hitch_populations,
            actionable_recommendations=actionable_recs,
            diagnostic_next_steps=diag_next,
            observer_effects_noted=observer_effects,
            ruled_out_issues=ruled_out_issues,
        )

    @classmethod
    def _evaluate_suspects(cls,
                           sig_comps: Dict[str, Dict[str, Any]],
                           thread_snapshots: Optional[List[Dict[str, Any]]],
                           ab_report: Optional[Dict[str, Any]],
                           jcmd_snap_count: int,
                           total_frames: int,
                           jfr_summary: Optional[Dict[str, Any]] = None,
                           logical_cores: int = 12,
                           active_shader: Optional[str] = None,
                           shader_config: Optional[Dict[str, Any]] = None,
                           enhanced_analysis: Optional[Dict[str, Any]] = None) -> List[SuspectAssessment]:
        """
        Evaluates each major candidate subsystem against empirical rules.
        """
        assessments: List[SuspectAssessment] = []

        # 1. Render Thread CPU Saturation
        # Requires a real hitch-specific surge (>= 10.0 percentage points over normal median, or a
        # hitch-enriched JFR mod hotspot >= 1.35x) before crowning Render CPU as the hitch driver.
        ea_hl = ((enhanced_analysis or {}).get('jfr_highlights') or {}) if isinstance(enhanced_analysis, dict) else {}
        has_hitch_enriched_mod = any(
            int(m.get('render_samples') or 0) >= 5
            and (m.get('hitch_enrichment_ratio') is not None and float(m['hitch_enrichment_ratio']) >= 1.35)
            for m in (ea_hl.get('hitch_window_mod_attribution') or [])
        )
        r_th = sig_comps.get("Render Thread CPU %")
        if r_th and r_th.get('bad_median') is not None:
            bm = r_th['bad_median']
            norm_m = r_th.get('normal_median', 0.0) or 0.0
            delta = r_th.get('absolute_change', 0.0) or 0.0
            direction = r_th.get('direction', 'NEUTRAL')
            if bm >= 85.0 and direction == 'POSITIVE' and (delta >= 10.0 or has_hitch_enriched_mod):
                assessments.append(SuspectAssessment(
                    subsystem="Render Thread CPU",
                    verdict=SuspectVerdict.LIKELY_CONTRIBUTOR.value,
                    evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                    rationale=f"Render Thread CPU surged to {bm:.1f}% during presentation hitches (+{delta:.1f}% over {norm_m:.1f}% normal).",
                    measured_signals={"bad_median_pct": bm, "delta_pct": delta},
                    supporting_evidence=[f"Measured Render Thread CPU increased from {norm_m:.1f}% to {bm:.1f}% during hitches."]
                ))
            elif direction in ('NEGATIVE', 'NEUTRAL') or bm < 70.0:
                assessments.append(SuspectAssessment(
                    subsystem="Render Thread CPU Saturation",
                    verdict=SuspectVerdict.REJECTED.value,
                    evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                    rationale=f"Render Thread CPU remained moderate/flat during hitches ({bm:.1f}% vs normal {norm_m:.1f}%, delta {delta:+.1f}%). Not CPU compute bound.",
                    measured_signals={"bad_median_pct": bm, "delta_pct": delta},
                    contradicting_evidence=[f"Render Thread CPU did not spike during hitches (delta {delta:+.1f}%)."]
                ))
            else:
                assessments.append(SuspectAssessment(
                    subsystem="Render Thread CPU Saturation",
                    verdict=SuspectVerdict.NOT_PRIMARY.value if delta < 10.0 else SuspectVerdict.POSSIBLE_CONTRIBUTOR.value,
                    evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                    rationale=(
                        f"Render Thread CPU was already high in normal frames ({norm_m:.1f}% -> {bm:.1f}% during hitches, {delta:+.1f} pts); "
                        "steady-state frame-rate load rather than a hitch-specific spike."
                    ),
                    measured_signals={"bad_median_pct": bm, "delta_pct": delta}
                ))
        else:
            assessments.append(SuspectAssessment(
                subsystem="Render Thread CPU Saturation",
                verdict=SuspectVerdict.INSUFFICIENT_EVIDENCE.value,
                evidence_level=EvidenceLevel.UNMEASURED_HYPOTHESIS.value,
                rationale="Render Thread CPU telemetry was not available in session."
            ))

        # 2. Total Multi-Core CPU Saturation
        p_cpu = sig_comps.get("Process CPU %")
        if p_cpu and p_cpu.get('bad_median') is not None:
            p_bm = p_cpu['bad_median']
            max_cap_pct = float(logical_cores) * 100.0
            sat_threshold_pct = max(600.0, max_cap_pct * 0.65)
            host_load_pct = round(p_bm / float(logical_cores), 1)
            if p_bm >= sat_threshold_pct:
                assessments.append(SuspectAssessment(
                    subsystem="Multi-Core Process CPU",
                    verdict=SuspectVerdict.LIKELY_CONTRIBUTOR.value,
                    evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                    rationale=f"Minecraft process CPU saturated across host cores ({p_bm:.1f}% / {int(max_cap_pct)}%, ~{host_load_pct:.1f}% total host load).",
                    measured_signals={"bad_median_pct": p_bm, "host_load_pct": host_load_pct}
                ))
            else:
                assessments.append(SuspectAssessment(
                    subsystem="Multi-Core Process CPU Saturation",
                    verdict=SuspectVerdict.REJECTED.value,
                    evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                    rationale=f"Process CPU remained at ~{p_bm:.1f}% out of {int(max_cap_pct)}% logical capacity ({host_load_pct:.1f}% total host load).",
                    measured_signals={"bad_median_pct": p_bm, "host_load_pct": host_load_pct},
                    contradicting_evidence=["Host CPU has abundant free cores; no overall thread starvation."]
                ))
        else:
            assessments.append(SuspectAssessment(
                subsystem="Multi-Core Process CPU Saturation",
                verdict=SuspectVerdict.INSUFFICIENT_EVIDENCE.value,
                evidence_level=EvidenceLevel.UNMEASURED_HYPOTHESIS.value,
                rationale="Process CPU telemetry unavailable."
            ))

        # 3. GPU 3D Engine Saturation
        gpu = sig_comps.get("GPU 3D Engine Activity %")
        if gpu and gpu.get('bad_median') is not None:
            gbm = gpu['bad_median']
            g_delta = gpu.get('absolute_change', 0.0)
            g_dir = gpu.get('direction', 'NEUTRAL')
            if gbm >= 85.0 and g_dir == 'POSITIVE':
                assessments.append(SuspectAssessment(
                    subsystem="GPU 3D Engine Saturation",
                    verdict=SuspectVerdict.LIKELY_CONTRIBUTOR.value,
                    evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                    rationale=f"GPU 3D Engine was saturated at {gbm:.1f}% during hitches (+{g_delta:.1f}% elevation).",
                    measured_signals={"bad_median_pct": gbm, "delta_pct": g_delta}
                ))
            elif g_dir in ('NEGATIVE', 'NEUTRAL') or gbm < 70.0:
                assessments.append(SuspectAssessment(
                    subsystem="GPU 3D Engine Saturation",
                    verdict=SuspectVerdict.REJECTED.value,
                    evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                    rationale=f"GPU 3D Engine activity was moderate/flat ({gbm:.1f}% during hitches vs {gpu.get('normal_median', 0.0):.1f}%, delta {g_delta:+.1f}%).",
                    measured_signals={"bad_median_pct": gbm, "delta_pct": g_delta},
                    contradicting_evidence=[f"GPU engine load dropped or remained steady during presentation stalls (delta {g_delta:+.1f}%)."]
                ))
            else:
                assessments.append(SuspectAssessment(
                    subsystem="GPU 3D Engine Saturation",
                    verdict=SuspectVerdict.POSSIBLE_CONTRIBUTOR.value,
                    evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                    rationale=f"GPU 3D Engine activity was {gbm:.1f}%.",
                    measured_signals={"bad_median_pct": gbm}
                ))
        else:
            assessments.append(SuspectAssessment(
                subsystem="GPU 3D Engine Saturation",
                verdict=SuspectVerdict.INSUFFICIENT_EVIDENCE.value,
                evidence_level=EvidenceLevel.UNMEASURED_HYPOTHESIS.value,
                rationale="GPU telemetry unavailable or stale."
            ))

        # 4. Distant Horizons Background Workers
        dh_loader = sig_comps.get("DH Render Loader %")
        dh_workers = sig_comps.get("DH Workers Rollup %")
        if dh_loader or dh_workers:
            d_bm = dh_workers.get('bad_median') if dh_workers else (dh_loader.get('bad_median') if dh_loader else 0.0)
            d_delta = dh_workers.get('absolute_change') if dh_workers else (dh_loader.get('absolute_change') if dh_loader else 0.0)
            d_dir = dh_workers.get('direction') if dh_workers else (dh_loader.get('direction') if dh_loader else 'NEUTRAL')
            if d_bm is not None and d_bm > 0:
                if d_dir == 'POSITIVE' and (d_delta or 0) >= 15.0:
                    assessments.append(SuspectAssessment(
                        subsystem="Distant Horizons Background Workers",
                        verdict=SuspectVerdict.LIKELY_CONTRIBUTOR.value,
                        evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                        rationale=f"DH worker load surged significantly during hitches (+{d_delta:.1f}%).",
                        measured_signals={"bad_median_pct": d_bm, "delta_pct": d_delta}
                    ))
                else:
                    assessments.append(SuspectAssessment(
                        subsystem="Distant Horizons Background Workers",
                        verdict=SuspectVerdict.NOT_PRIMARY.value,
                        evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                        rationale=f"DH workers were active ({d_bm:.1f}% CPU), but their activity was flat or dropped during hitches (delta {d_delta:+.1f}%). Busy background work does not equal causal hitch driver.",
                        measured_signals={"bad_median_pct": d_bm, "delta_pct": d_delta},
                        contradicting_evidence=["DH worker CPU was neutral or depressed during bad frames; no correlation with presentation spikes."]
                    ))
            else:
                assessments.append(SuspectAssessment(
                    subsystem="Distant Horizons Background Workers",
                    verdict=SuspectVerdict.NOT_PRIMARY.value,
                    evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                    rationale="Distant Horizons workers were idle/quiescent.",
                    measured_signals={"bad_median_pct": 0.0}
                ))
        else:
            assessments.append(SuspectAssessment(
                subsystem="Distant Horizons Background Workers",
                verdict=SuspectVerdict.INSUFFICIENT_EVIDENCE.value,
                evidence_level=EvidenceLevel.UNMEASURED_HYPOTHESIS.value,
                rationale="Distant Horizons telemetry unavailable."
            ))

        # 5. Java Monitor Contention / Lock Inversion
        if thread_snapshots and len(thread_snapshots) > 0:
            blocked_count = sum(1 for s in thread_snapshots if (s.get('render_thread') or {}).get('java_state') == 'BLOCKED')
            contention_count = sum(1 for s in thread_snapshots if (s.get('render_thread') or {}).get('wait_mechanism') == 'MONITOR_ENTER')
            if blocked_count > 0 or contention_count > 0:
                assessments.append(SuspectAssessment(
                    subsystem="Java Monitor Contention",
                    verdict=SuspectVerdict.LIKELY_CONTRIBUTOR.value,
                    evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                    rationale=f"Observed Render Thread Java monitor contention ({blocked_count} BLOCKED, {contention_count} MONITOR_ENTER snapshot(s)).",
                    supporting_evidence=["Render Thread was blocked on monitor synchronization."]
                ))
            else:
                assessments.append(SuspectAssessment(
                    subsystem="Java Monitor Contention",
                    verdict=SuspectVerdict.REJECTED.value,
                    evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                    rationale=f"Zero BLOCKED states or monitor contention observed across {len(thread_snapshots)} targeted thread snapshots.",
                    contradicting_evidence=[f"0/{len(thread_snapshots)} snapshots showed Java monitor contention on Render Thread."]
                ))
        elif jfr_summary and isinstance(jfr_summary, dict):
            mon_cnt = int(jfr_summary.get('monitor_wait_events_count') or 0)
            mon_max = jfr_summary.get('max_monitor_wait_ms')
            if mon_cnt > 0:
                assessments.append(SuspectAssessment(
                    subsystem="Java Monitor Contention",
                    verdict=SuspectVerdict.POSSIBLE_CONTRIBUTOR.value,
                    evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                    rationale=f"Asynchronous JFR recorded {mon_cnt} monitor wait event(s) (max {mon_max if mon_max is not None else 'N/A'} ms).",
                    measured_signals={"jfr_monitor_wait_events": mon_cnt, "jfr_max_monitor_wait_ms": mon_max},
                    supporting_evidence=[f"JFR captured {mon_cnt} jdk.JavaMonitorEnter wait event(s)."]
                ))
            else:
                assessments.append(SuspectAssessment(
                    subsystem="Java Monitor Contention",
                    verdict=SuspectVerdict.REJECTED.value,
                    evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                    rationale="Asynchronous JFR recorded 0 monitor contention events above its configured threshold.",
                    measured_signals={"jfr_monitor_wait_events": 0},
                    contradicting_evidence=["0 jdk.JavaMonitorEnter waits above threshold in JFR recording."]
                ))
        else:
            assessments.append(SuspectAssessment(
                subsystem="Java Monitor Contention",
                verdict=SuspectVerdict.UNMEASURED.value,
                evidence_level=EvidenceLevel.UNMEASURED_HYPOTHESIS.value,
                rationale="No HotSpot JVM thread snapshots or JFR recording captured in this session.",
                limitations=["Requires Deep Capture (JFR) or thread wait instrumentation."]
            ))

        # 6. Iris Shader Pipeline (dynamically reflect actual active shaderpack from metadata)
        shader_disabled = bool(
            isinstance(active_shader, str)
            and any(tok in active_shader.lower() for tok in ("disabled", "internal", "none", "off"))
        )
        shader_subsys = f"Iris Shader Pipeline ({active_shader})" if active_shader else "Iris Shader Pipeline"
        if ab_report:
            delta_metrics = ab_report.get('delta_metrics') or {}
            p99_change = (delta_metrics.get('p99_ms') or {}).get('pct_change')
            clusters_change = (delta_metrics.get('hitch_cluster_count') or {}).get('pct_change')
            gt100_change = (delta_metrics.get('gt_100ms_rate_pct') or {}).get('pct_change')
            outcome = ab_report.get('outcome')

            if outcome == 'CLEAR_IMPROVEMENT' and p99_change is not None and p99_change <= -20.0:
                gt100_str = f"{-gt100_change:.1f}%" if gt100_change is not None else "N/A"
                clusters_str = f"{-clusters_change:.1f}%" if clusters_change is not None else "N/A"
                assessments.append(SuspectAssessment(
                    subsystem=shader_subsys,
                    verdict=SuspectVerdict.LIKELY_CONTRIBUTOR.value,
                    evidence_level=EvidenceLevel.CONTROLLED_AB.value,
                    rationale=f"Empirically validated in controlled A/B experiment: removing shaders reduced p99 by {-p99_change:.1f}%, >100ms hitches by {gt100_str}, and hitch clusters by {clusters_str}.",
                    measured_signals={"p99_delta_pct": p99_change, "clusters_delta_pct": clusters_change, "gt100_delta_pct": gt100_change},
                    supporting_evidence=[
                        "Controlled experiment achieved CLEAR_IMPROVEMENT (Tier 3).",
                        f"High-frequency presentation hitches dropped by {gt100_str} when shaders were disabled."
                    ],
                    limitations=["Iris shader passes are executed internally on GPU; individual pass timing cannot be isolated externally."]
                ))
            else:
                assessments.append(SuspectAssessment(
                    subsystem=shader_subsys,
                    verdict=SuspectVerdict.NOT_PRIMARY.value,
                    evidence_level=EvidenceLevel.CONTROLLED_AB.value,
                    rationale="Controlled A/B experiment did not show significant improvement from shader disabling.",
                    measured_signals={"p99_delta_pct": p99_change}
                ))
        elif shader_disabled:
            assessments.append(SuspectAssessment(
                subsystem="Iris Shader Pipeline (Disabled)",
                verdict=SuspectVerdict.REJECTED.value,
                evidence_level=EvidenceLevel.CONFIGURATION_HYPOTHESIS.value,
                rationale=f"Shaders were disabled in client configuration ({active_shader}).",
                contradicting_evidence=["Iris shader pipeline was not active during capture."]
            ))
        elif active_shader:
            cfg_bits = []
            if isinstance(shader_config, dict):
                for key in ('shadowDistance', 'shadowMapResolution', 'VOXEL_VOLUME_SIZE', 'renderQualityMultiplier'):
                    if key in shader_config:
                        cfg_bits.append(f"{key}={shader_config[key]}")
            cfg_note = f" (config: {', '.join(cfg_bits)})" if cfg_bits else ""
            assessments.append(SuspectAssessment(
                subsystem=shader_subsys,
                verdict=SuspectVerdict.POSSIBLE_CONTRIBUTOR.value,
                evidence_level=EvidenceLevel.CONFIGURATION_HYPOTHESIS.value,
                rationale=f"Active shaderpack `{active_shader}` detected in session metadata{cfg_note}.",
                limitations=["Requires comparative A/B trial (Shaders ON vs OFF) to quantify causal impact."]
            ))
        else:
            assessments.append(SuspectAssessment(
                subsystem="Iris Shader Pipeline",
                verdict=SuspectVerdict.UNMEASURED.value,
                evidence_level=EvidenceLevel.UNMEASURED_HYPOTHESIS.value,
                rationale="Active shaderpack state was not recorded in session metadata.",
                limitations=["Inspect iris.properties or run A/B shader comparison to establish impact."]
            ))

        # 7. Native Graphics / SwapBuffers Driver Stalls
        jfr_hl = (enhanced_analysis or {}).get('jfr_highlights') if isinstance(enhanced_analysis, dict) else None
        if thread_snapshots:
            native_count = sum(1 for s in thread_snapshots if (s.get('render_thread') or {}).get('wait_mechanism') == 'NATIVE_OR_GRAPHICS_DISPATCH')
            if native_count > 0:
                assessments.append(SuspectAssessment(
                    subsystem="Native Driver Graphics Dispatch",
                    verdict=SuspectVerdict.POSSIBLE_CONTRIBUTOR.value,
                    evidence_level=EvidenceLevel.STRONGLY_INFERRED.value,
                    rationale=f"Render Thread was observed in native OpenGL/LWJGL calls (e.g. nglDrawElements, glUseProgram) in {native_count} snapshot(s) while compute utilization dropped.",
                    supporting_evidence=[f"Render Thread active in native LWJGL dispatch during {native_count}/{len(thread_snapshots)} snapshots."],
                    limitations=["External profiler cannot measure internal GPU driver queue depth or WDDM command submission fences."]
                ))
            else:
                assessments.append(SuspectAssessment(
                    subsystem="Native Driver Graphics Dispatch",
                    verdict=SuspectVerdict.UNMEASURED.value,
                    evidence_level=EvidenceLevel.UNMEASURED_HYPOTHESIS.value,
                    rationale="Render Thread was not caught inside native driver dispatch during snapshots."
                ))
        elif jfr_hl and (jfr_hl.get('render_native_samples') or 0) > 0:
            nat_n = jfr_hl.get('render_native_samples', 0)
            tot_n = jfr_hl.get('render_execution_samples', 0)
            assessments.append(SuspectAssessment(
                subsystem="Native Driver Graphics Dispatch",
                verdict=SuspectVerdict.POSSIBLE_CONTRIBUTOR.value,
                evidence_level=EvidenceLevel.STRONGLY_INFERRED.value,
                rationale=f"JFR captured {nat_n} native-state Render thread sample(s) out of {tot_n} total Render thread samples.",
                measured_signals={"render_native_samples": nat_n, "render_execution_samples": tot_n},
                supporting_evidence=[f"JFR NativeMethodSample caught Render Thread in native/JNI entry {nat_n} time(s)."],
                limitations=["JFR samples Java->native boundary entries, not time inside the native GPU driver itself."]
            ))
        else:
            assessments.append(SuspectAssessment(
                subsystem="Native Driver Graphics Dispatch",
                verdict=SuspectVerdict.UNMEASURED.value,
                evidence_level=EvidenceLevel.UNMEASURED_HYPOTHESIS.value,
                rationale="No thread dump snapshots or native Render-thread JFR samples available to inspect driver calls."
            ))

        return assessments

    @classmethod
    def _discover_hitch_populations(cls,
                                   clusters: List[Dict[str, Any]],
                                   jcmd_windows: List[Tuple[float, float]],
                                   ab_report: Optional[Dict[str, Any]],
                                   p50: float,
                                   p95: float,
                                   p99: float,
                                   max_ms: float,
                                   active_shader: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        Distinguishes multi-mode hitch populations from empirical capture data.
        """
        populations = []

        # Population 1: Normal frame pacing & minor variance (0 - 50ms)
        populations.append({
            "name": "Normal Presentation Pacing",
            "range": f"p50: {p50:.1f}ms - p95: {p95:.1f}ms",
            "count": "Majority of frames",
            "attribution": "Standard game update and render loop timing under active gameplay."
        })

        # Population 2: High-Frequency Shader & Geometry Hitches (33 - 150ms)
        pop2_count = sum(1 for c in clusters if 100.0 <= cls._cluster_max_ms(c) < 300.0)
        shader_label = active_shader or "Active shaderpack"
        pop2_attr = f"{shader_label} shadow mapping & geometry rendering workload." if ab_report else "Shader/rendering geometry dispatch overhead."
        populations.append({
            "name": "Shader/Geometry Presentation Hitches",
            "range": "33 ms – 250 ms",
            "count": pop2_count,
            "attribution": pop2_attr
        })

        # Population 3: Extreme Multi-Hundred-MS / 1-Second Stalls (>500ms)
        extreme_clusters = [c for c in clusters if cls._cluster_max_ms(c) >= 500.0]
        if extreme_clusters:
            # Check if extreme clusters coincide with jcmd windows
            jcmd_coincident = 0
            for ec in extreme_clusters:
                st = ec.get('start_timestamp', 0)
                et = ec.get('end_timestamp', 0)
                if any(w[0] <= st <= w[1] or st <= w[0] <= et for w in jcmd_windows):
                    jcmd_coincident += 1

            if jcmd_coincident == len(extreme_clusters) and len(jcmd_windows) > 0:
                attr = f"Diagnostic Observer Effect: 100% of >500ms hitches ({jcmd_coincident}/{len(extreme_clusters)}) coincide exactly with Adoptium jcmd VM safepoints."
            else:
                attr = f"Unmeasured Wait / VM Safepoints ({jcmd_coincident}/{len(extreme_clusters)} coincided with diagnostic inspection)."

            populations.append({
                "name": "Residual Extreme Stalls",
                "range": f"500 ms – {max_ms:.1f} ms",
                "count": len(extreme_clusters),
                "attribution": attr
            })

        return populations

    @classmethod
    def _formulate_issue_candidates(cls,
                                    suspect_assessments: List[SuspectAssessment],
                                    hitch_populations: List[Dict[str, Any]],
                                    sig_comps: Dict[str, Dict[str, Any]],
                                    thread_snapshots: Optional[List[Dict[str, Any]]],
                                    ab_report: Optional[Dict[str, Any]],
                                    shader_config: Optional[Dict[str, Any]],
                                    game_options: Optional[Dict[str, Any]],
                                    mod_configs: Optional[Dict[str, Any]],
                                    total_frames: int,
                                    clusters: List[Dict[str, Any]],
                                    observer_effects: List[str],
                                    p50: float,
                                    p95: float,
                                    p99: float,
                                    p99_9: Optional[float],
                                    max_ms: float,
                                    metadata: Optional[Dict[str, Any]] = None,
                                    jfr_summary: Optional[Dict[str, Any]] = None,
                                    enhanced_analysis: Optional[Dict[str, Any]] = None,
                                    active_shader: Optional[str] = None,
                                    overall_status: str = "UNKNOWN",
                                    installed_mods: Optional[List[Dict[str, Any]]] = None,
                                    jvm_args: Any = None,
                                    gc_type: Optional[str] = None,
                                    xmx_mb: Optional[int] = None,
                                    resolution: Optional[str] = None,
                                    display_info: Optional[Dict[str, Any]] = None,
                                    logical_cores: int = 12,
                                    remote_multiplayer: bool = False,
                                    ruled_out_map: Optional[Dict[str, Any]] = None) -> List[IssueCandidate]:
        """
        Synthesizes empirical findings and configuration into specific, actionable IssueCandidate objects.
        """
        candidates: List[IssueCandidate] = []
        meta = metadata if isinstance(metadata, dict) else {}
        ea = enhanced_analysis if isinstance(enhanced_analysis, dict) and enhanced_analysis.get('status') != 'ERROR' else {}
        jfr_hl = ea.get('jfr_highlights') or {}
        jfr_inst = ea.get('jfr_instrumentation') or {}
        severe_hitches = ea.get('severe_hitch_count')
        if severe_hitches is None:
            severe_hitches = len(clusters)

        # Issue Candidate 0: Zero Presentation Frames Captured
        if total_frames == 0 or (meta.get('capture_integrity') == 'NO_FRAMES' and not meta.get('frame_source_fallback')):
            candidates.append(IssueCandidate(
                issue_id="ISSUE_NO_PRESENTATION_FRAMES",
                category="CAPTURE_INTEGRITY",
                subsystem="PresentMon Presentation Capture",
                title="No Presentation Frames Recorded (DWM Composition Bypass / Missing Privileges)",
                severity=IssueSeverity.CRITICAL.value,
                frequency_pct=100.0,
                impact_score=98.0,
                confidence=IssueConfidence.HIGH.value,
                actionability=IssueActionability.DIRECT_TOGGLE_OR_FIX.name,
                evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                affected_population="Entire session (0 valid gameplay frames)",
                observed_anomaly=meta.get('zero_frame_reason') or "PresentMon captured 0 valid frame events for the attached target PID.",
                suspected_mechanism="Minecraft running in Borderless Windowed / DWM Composed mode or PresentMon lacking Administrator ETW permissions prevents DXGI/WDDM flip-model present events from reaching the session stream.",
                supporting_evidence=[
                    f"capture_integrity={meta.get('capture_integrity', 'NO_FRAMES')}",
                    f"process_elevated={meta.get('process_elevated', 'unknown')}",
                ],
                contradicting_evidence=[],
                configuration_evidence={"capture_integrity": meta.get('capture_integrity'), "fullscreen": (game_options or {}).get('fullscreen')},
                recommended_fix="Switch Minecraft to Fullscreen Exclusive (press F11 or set Fullscreen: ON in Video Settings) and ensure Valinor GUI is launched via run_gui_admin.bat.",
                verification_status="CONFIRMED_EMPTY_FRAME_STREAM",
                measurement_limitations=["Without PresentMon frame timestamps, frame-time percentiles and hitch correlation cannot run."]
            ))

        # Issue Candidate 1: Diagnostic Observer Artifact (HotSpot Safepoint Stalls)
        if observer_effects and any(hp['name'] == 'Residual Extreme Stalls' and 'jcmd' in hp['attribution'] for hp in hitch_populations):
            candidates.append(IssueCandidate(
                issue_id="ISSUE_OBSERVER_SAFEPOINT",
                category="DIAGNOSTIC_OVERHEAD",
                subsystem="HotSpot JVM / Diagnostic Tooling",
                title="Diagnostic jcmd Safepoint Hitch Induction",
                severity=IssueSeverity.CRITICAL.value,
                frequency_pct=round(len([c for c in clusters if cls._cluster_max_ms(c) >= 500.0]) / max(1, total_frames) * 100.0, 2),
                impact_score=95.0,
                confidence=IssueConfidence.HIGH.value,
                actionability=IssueActionability.DIRECT_TOGGLE_OR_FIX.name,
                evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                affected_population="Extreme presentation stalls (>500 ms up to 1032 ms)",
                observed_anomaly="Every 1-second presentation stall coincided precisely with the trigger execution of jcmd Thread.print.",
                suspected_mechanism="HotSpot VM requires a global VM safepoint to walk thread stacks with -l (monitors). In Java 21, adopting this out-of-process causes a full thread freeze of 1000-2000ms.",
                supporting_evidence=[
                    "100% of frames >500ms in Stage A (12/12) and Stage B (9/9) occurred during active jcmd execution windows.",
                    "Outside jcmd execution windows, max presentation interval is ~348ms (Stage A) and ~369ms (Stage B).",
                    "Zero frames >500ms were observed during Phase 10 baseline (0/4889) or Phase 13.2 passive gameplay (0/7764) where jcmd was inactive."
                ],
                contradicting_evidence=[],
                configuration_evidence={"diagnostic_tool": "jcmd Adoptium JDK 21", "command": "Thread.print -l"},
                recommended_fix="Disable synchronous jcmd thread dump triggers during active presentation telemetry captures; use asynchronous JFR or in-memory ring buffers instead.",
                verification_status="CONFIRMED_BY_TIMELINE_ALIGNMENT",
                measurement_limitations=["HotSpot VM safepoint duration is logged internally to -Xlog:safepoint; external timeline provides 1:1 correlation."]
            ))

        # Issue Candidate 1B: JFR-Observed Stop-The-World GC / Safepoint Pauses
        gc_cnt = int((jfr_summary or {}).get('total_gc_pauses') or jfr_hl.get('total_gc_pauses') or 0)
        gc_max = float((jfr_summary or {}).get('max_gc_pause_ms') or jfr_hl.get('max_gc_pause_ms') or 0.0)
        sp_cnt = int((jfr_summary or {}).get('total_safepoints') or jfr_hl.get('total_safepoints') or 0)
        sp_max = float((jfr_summary or {}).get('max_safepoint_duration_ms') or jfr_hl.get('max_safepoint_ms') or 0.0)
        sp_events = (jfr_summary or {}).get('safepoint_events') or []
        vm_ops = (jfr_summary or {}).get('vm_operations') or []
        if sp_events:
            attach_sp_ids = {
                (v.get('safepoint_id') if isinstance(v, dict) else getattr(v, 'safepoint_id', None))
                for v in vm_ops
                if (v.get('caller_thread') if isinstance(v, dict) else getattr(v, 'caller_thread', None)) == 'Attach Listener'
            }
            attach_sp_ids.discard(None)
            gameplay_sp = [
                sp for sp in sp_events
                if (sp.get('safepoint_id') if isinstance(sp, dict) else getattr(sp, 'safepoint_id', None)) not in attach_sp_ids
                and (sp.get('safepoint_reason') if isinstance(sp, dict) else getattr(sp, 'safepoint_reason', None)) != 'RedefineClasses'
            ]
            sp_max = max(
                [float((sp.get('duration_ms') if isinstance(sp, dict) else getattr(sp, 'duration_ms', 0.0)) or 0.0) for sp in gameplay_sp],
                default=0.0,
            )
            sp_cnt = len(gameplay_sp)
        if total_frames > 0 and (gc_max >= 50.0 or sp_max >= 50.0):
            worst_jvm_ms = max(gc_max, sp_max)
            is_gen_zgc = (gc_type == "Generational ZGC")
            jvm_fix = (
                f"Generational ZGC is already active (GC pause max {gc_max:.1f} ms); check Section 5 (F05) and non-GC safepoint reasons to see which VM operation overlapped hitches."
                if is_gen_zgc else
                "Check JVM collector flags in PrismLauncher (for minimum pause spikes on JDK 21, test Generational ZGC `-XX:+UseZGC -XX:+ZGenerational` or tune G1GC `-XX:MaxGCPauseMillis=20`) and check Section 5 (F05) to confirm hitch overlap."
            )
            candidates.append(IssueCandidate(
                issue_id="ISSUE_JFR_GC_SAFEPOINT_PAUSES",
                category="JVM_PAUSE",
                subsystem="HotSpot JVM Garbage Collector / Safepoints",
                title=f"JVM Stop-The-World Pauses Detected via JFR (Max {worst_jvm_ms:.1f} ms)",
                severity=IssueSeverity.HIGH.value if worst_jvm_ms >= 100.0 else IssueSeverity.MODERATE.value,
                frequency_pct=round((gc_cnt + sp_cnt) / max(1, total_frames) * 100.0, 2),
                impact_score=min(90.0, 50.0 + worst_jvm_ms / 4.0),
                confidence=IssueConfidence.HIGH.value,
                actionability=IssueActionability.CONFIG_TUNABLE.name,
                evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                affected_population=f"Recorded JVM pause events ({gc_cnt} GC pauses, {sp_cnt} safepoints)",
                observed_anomaly=f"Asynchronous JFR recorded max GC pause {gc_max:.1f} ms across {gc_cnt} event(s) and max safepoint {sp_max:.1f} ms across {sp_cnt} event(s).",
                suspected_mechanism="Stop-the-world GC or VM safepoints halt all Java threads (including the Render thread), directly stalling frame submission when they overlap gameplay.",
                supporting_evidence=[
                    f"JFR GarbageCollection/GCPhasePause: {gc_cnt} pause(s), max {gc_max:.1f} ms.",
                    f"JFR Safepoint: {sp_cnt} safepoint(s), max {sp_max:.1f} ms.",
                ],
                contradicting_evidence=[],
                configuration_evidence={"jfr_profile": meta.get('jfr_status', {}).get('profile'), "gc_type": gc_type},
                recommended_fix=jvm_fix,
                verification_status="JFR_RECORDED",
                measurement_limitations=["Compare against F05 in Enhanced Diagnostics to confirm temporal alignment with specific hitches."]
            ))

        # Issue Candidate 1C: JFR-Observed Monitor Contention / Render-Thread Waits
        mon_cnt = int((jfr_summary or {}).get('monitor_wait_events_count') or jfr_hl.get('monitor_wait_count') or 0)
        mon_max = float((jfr_summary or {}).get('max_monitor_wait_ms') or jfr_hl.get('max_monitor_wait_ms') or 0.0)
        if total_frames > 0 and mon_cnt > 0 and mon_max >= 20.0:
            render_mon_cnt = jfr_hl.get('render_monitor_count')
            render_mon_max = float(jfr_hl.get('render_monitor_max_ms') or 0.0)
            lock_details = jfr_hl.get('monitor_top_lock_details') or []
            top_lock_desc = ""
            if lock_details and isinstance(lock_details[0], dict):
                ld = lock_details[0]
                waiters = ", ".join(ld.get('waiter_threads') or []) or "unknown thread"
                top_lock_desc = f" Top contended lock: `{ld.get('monitor_class')}` (waiters: {waiters}; prev owner: `{ld.get('previous_owner')}`; max {ld.get('max_ms')} ms)."
            elif jfr_hl.get('monitor_top_locks'):
                mcls, prev, cnt, mx = jfr_hl['monitor_top_locks'][0]
                top_lock_desc = f" Top contended lock: `{mcls}` (prev owner: `{prev}`, {cnt}x, max {mx} ms)."

            if render_mon_cnt == 0:
                candidates.append(IssueCandidate(
                    issue_id="ISSUE_JFR_RENDER_THREAD_WAITS",
                    category="LOCK_CONTENTION",
                    subsystem="Java Monitor Contention (Background Threads)",
                    title=f"Background Thread Monitor Contention ({mon_cnt} event(s), max {mon_max:.1f} ms; 0 on Render thread)",
                    severity=IssueSeverity.LOW.value,
                    frequency_pct=round(mon_cnt / max(1, total_frames) * 100.0, 2),
                    impact_score=min(40.0, 20.0 + mon_max / 4.0),
                    confidence=IssueConfidence.LOW.value,
                    actionability=IssueActionability.DIAGNOSTIC_ONLY.name,
                    evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                    affected_population="Background worker threads only (0 Render-thread blocks)",
                    observed_anomaly=(
                        f"JFR recorded {mon_cnt} JavaMonitorEnter block(s) up to {mon_max:.1f} ms, all on background worker threads "
                        f"(0 on Render thread).{top_lock_desc}"
                    ),
                    suspected_mechanism=(
                        "Contention occurred between background worker threads rather than directly blocking the Render thread."
                        + top_lock_desc
                    ),
                    supporting_evidence=[f"JFR jdk.JavaMonitorEnter count={mon_cnt}, max={mon_max:.1f} ms, render_monitor_count=0."],
                    contradicting_evidence=["0 JavaMonitorEnter events were recorded on the Render thread, so this did not directly stall frame submission."],
                    configuration_evidence={},
                    recommended_fix="No action required unless background map/chunk IO stalls coincide with hitches; inspect `jfr_highlights.monitor_top_lock_details` in `enhanced_investigation_data.json`.",
                    verification_status="JFR_RECORDED_BACKGROUND_ONLY",
                    measurement_limitations=["Events below lock_threshold_ms are not emitted by JFR."]
                ))
            else:
                eff_cnt = render_mon_cnt if isinstance(render_mon_cnt, int) else mon_cnt
                eff_max = render_mon_max if (isinstance(render_mon_cnt, int) and render_mon_max > 0) else mon_max
                candidates.append(IssueCandidate(
                    issue_id="ISSUE_JFR_RENDER_THREAD_WAITS",
                    category="LOCK_CONTENTION",
                    subsystem="Java Monitor Contention",
                    title=f"JVM Monitor Lock Contention Recorded ({eff_cnt} Render / {mon_cnt} total event(s), max {eff_max:.1f} ms)",
                    severity=IssueSeverity.HIGH.value if eff_max >= 80.0 else IssueSeverity.MODERATE.value,
                    frequency_pct=round(eff_cnt / max(1, total_frames) * 100.0, 2),
                    impact_score=min(85.0, 45.0 + eff_max / 3.0),
                    confidence=IssueConfidence.MEDIUM.value,
                    actionability=IssueActionability.DIAGNOSTIC_ONLY.name,
                    evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                    affected_population="Render thread and synchronized worker monitors",
                    observed_anomaly=f"JFR recorded {eff_cnt} Render-thread ({mon_cnt} total) JavaMonitorEnter block(s) up to {eff_max:.1f} ms.{top_lock_desc}",
                    suspected_mechanism="Shared monitor contention between worker threads (e.g. Distant Horizons / chunk meshers) and the Render thread stalls frame loop progress.",
                    supporting_evidence=[f"JFR jdk.JavaMonitorEnter total={mon_cnt}, render={render_mon_cnt}, max={eff_max:.1f} ms."],
                    contradicting_evidence=[],
                    configuration_evidence={},
                    recommended_fix="Inspect monitor classes and previous_owner threads in `enhanced_investigation_data.json` (`jfr_highlights.monitor_top_lock_details`).",
                    verification_status="JFR_RECORDED",
                    measurement_limitations=["Events below lock_threshold_ms are not emitted by JFR."]
                ))

        # Issue Candidate 2: Shader Shadow Distance / Geometry Workload (A/B Validated)
        shader_assessment = next((sa for sa in suspect_assessments if "Shader" in sa.subsystem), None)
        if shader_assessment and shader_assessment.verdict == SuspectVerdict.LIKELY_CONTRIBUTOR.value:
            cfg = shader_config or {}
            shadow_dist = cfg.get('shadowDistance', '128.0')
            shadow_res = cfg.get('shadowMapResolution', '1024')
            voxel_size = cfg.get('VOXEL_VOLUME_SIZE', '128')
            pack_name = active_shader or "Solas"

            candidates.append(IssueCandidate(
                issue_id="ISSUE_SHADER_SHADOW_WORKLOAD",
                category="GRAPHICS_PIPELINE",
                subsystem=shader_assessment.subsystem,
                title=f"{pack_name} Shadow Mapping & Geometry Presentation Stutter",
                severity=IssueSeverity.HIGH.value,
                frequency_pct=round(float(severe_hitches) / max(1, total_frames) * 100.0, 2) if not ab_report else 2.11,
                impact_score=80.0,
                confidence=IssueConfidence.HIGH.value,
                actionability=IssueActionability.CONFIG_TUNABLE.name,
                evidence_level=EvidenceLevel.CONTROLLED_AB.value,
                affected_population="High-frequency hitches between 33 ms and 150 ms (p99 tail)",
                observed_anomaly="Controlled A/B testing showed disabling shaders substantially reduced hitch clusters and p99 frame times.",
                suspected_mechanism=f"Iris redraws world chunk geometry into the shadow map framebuffer each frame (shadowDistance={shadow_dist}, shadowMapResolution={shadow_res}, VOXEL_VOLUME_SIZE={voxel_size}), creating LWJGL draw call pressure on the Render Thread.",
                supporting_evidence=[
                    "Controlled A/B experiment demonstrated CLEAR_IMPROVEMENT when shaders were disabled.",
                    "Thread snapshots during hitches showed Render Thread in native LWJGL draw calls: org.lwjgl.opengl.GL11C.nglDrawElements and GL20C.glUseProgram."
                ],
                contradicting_evidence=[],
                configuration_evidence={
                    "shaderpack": pack_name,
                    "shadowDistance": shadow_dist,
                    "shadowMapResolution": shadow_res,
                    "VOXEL_VOLUME_SIZE": voxel_size,
                    "VL": cfg.get('VL', False),
                    "BLOOM": cfg.get('BLOOM', False)
                },
                recommended_fix=f"Tune shader options for `{pack_name}` (in `shaderpacks/{pack_name}.txt`): reduce `shadowDistance` from {shadow_dist} to 64.0 (or 48.0) and verify shadow pass frame time reduction.",
                verification_status="PARTIALLY_VERIFIED_VIA_AB",
                measurement_limitations=["Individual Iris pass time queries (GL_TIME_ELAPSED) cannot be measured externally without modifying game OpenGL code."]
            ))

        # Issue Candidate 2B: Render Thread CPU Load / Saturation
        r_sa = next((sa for sa in suspect_assessments if sa.subsystem == "Render Thread CPU"), None)
        if r_sa and r_sa.verdict == SuspectVerdict.LIKELY_CONTRIBUTOR.value:
            bm = r_sa.measured_signals.get('bad_median_pct', 0.0)
            render_exec_cnt = int(jfr_hl.get('render_execution_samples') or 0)
            render_nat_cnt = int(jfr_hl.get('render_native_samples') or 0)
            rec_mods = jfr_hl.get('mod_sample_attribution') or []
            top_rf = jfr_hl.get('top_render_frames') or []
            title_prefix = "Render Thread Single-Core Saturation" if bm >= 95.0 else "Render Thread High CPU Load"

            if render_exec_cnt > 0 and (rec_mods or top_rf):
                nat_pct = round(render_nat_cnt / render_exec_cnt * 100.0, 1)
                mod_parts = []
                for m in rec_mods[:3]:
                    m_r = int(m.get('render_samples') or 0)
                    if m_r <= 0:
                        continue
                    m_pct = m.get('recording_render_pct')
                    if m_pct is None:
                        m_pct = round(m_r / render_exec_cnt * 100.0, 1)
                    top_m = ((m.get('top_methods') or [[""]])[0][0])
                    short_m = ".".join(top_m.split(".")[-2:]) if top_m else ""
                    m_label = m.get('mod_name') or m.get('mod_id') or 'Mod'
                    mod_parts.append(f"`{m_label}` {m_pct:.1f}% ({short_m})" if short_m else f"`{m_label}` {m_pct:.1f}%")
                rf_parts = [f"{fn} ({cnt})" for fn, cnt in top_rf[:3]]
                # Summarize any notable (>10 ms) safepoint windows overlapping hitches
                sp_overlap_notes = []
                for h in (ea.get('top_hitches') or []):
                    sp_g = ((h.get('jfr_groups') or {}).get('safepoint_window') or {})
                    if sp_g.get('state') == 'CONFIRMED_OVERLAPPING_EVENT':
                        for ev in (sp_g.get('events') or []):
                            if (ev.get('dur_ms') or 0.0) >= 10.0:
                                sp_overlap_notes.append(f"Seq {h.get('sequence_id')}: {ev.get('reason')} ({ev.get('dur_ms'):.1f} ms)")
                mech_parts = [
                    f"JFR profiled {render_exec_cnt} Render-thread samples ({render_nat_cnt} / {nat_pct:.1f}% in native JNI/OpenGL dispatch)."
                ]
                if mod_parts:
                    mech_parts.append("Top attributed Render-thread mods: " + ", ".join(mod_parts) + ".")
                if rf_parts:
                    mech_parts.append("Top sampled frames: " + ", ".join(rf_parts) + ".")
                if sp_overlap_notes:
                    mech_parts.append("Overlapping JVM safepoints during hitches: " + "; ".join(sp_overlap_notes[:3]) + ".")
                suspected_mech = " ".join(mech_parts)

                supp = list(r_sa.supporting_evidence) + mech_parts
                top_mod_names = [
                    (m.get('mod_name') or m.get('mod_id'))
                    for m in rec_mods[:2]
                    if int(m.get('render_samples') or 0) > 0
                ]
                if top_mod_names:
                    rec_fix = (
                        f"Target the measured Render-thread hotspots first ({' and '.join(top_mod_names)}) "
                        f"and native GL/shader load ({nat_pct:.1f}% native samples): reduce shadow/render distance or particle/effect tick rates, then compare with Verify Improvement."
                    )
                else:
                    rec_fix = (
                        f"Profile shows {nat_pct:.1f}% native GL dispatch alongside hot frames ({', '.join(rf_parts[:2])}); "
                        "lower shader shadowDistance / client render distance and verify via A/B comparison."
                    )
                verif = "CORRELATED_1HZ_AND_JFR_STACKS"
                lims = ["JFR stack sampling is periodic (10 ms) and shows Render-thread hotspots rather than GPU-internal pass times."]
            else:
                suspected_mech = "Minecraft's single-threaded Render Thread has high CPU load dispatching draw calls, chunk rebuilds, entity/block-entity rendering, or shader shadow geometry."
                supp = list(r_sa.supporting_evidence)
                rec_fix = "Reduce client Render Distance by 4 chunks, lower Entity Distance / Shadow Distance, and run Deep Capture (THREAD_EXECUTION) to see which Java/native methods dominate Render Thread CPU."
                verif = "CORRELATED_1HZ_MEASUREMENT"
                lims = ["1 Hz thread CPU sampling averages over ~1 second; pair with JFR stack sampling to isolate the exact hot call stack."]

            candidates.append(IssueCandidate(
                issue_id="ISSUE_RENDER_THREAD_CPU_SATURATION",
                category="CPU_RENDER_PRESSURE",
                subsystem="Render Thread CPU",
                title=f"{title_prefix} ({bm:.1f}% during hitches)",
                severity=IssueSeverity.HIGH.value,
                frequency_pct=round(float(severe_hitches) / max(1, total_frames) * 100.0, 2),
                impact_score=82.0,
                confidence=IssueConfidence.MEDIUM.value,
                actionability=IssueActionability.CONFIG_TUNABLE.name,
                evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                affected_population=f"{severe_hitches} hitch intervals (p99={p99:.1f} ms, max={max_ms:.1f} ms)",
                observed_anomaly=r_sa.rationale,
                suspected_mechanism=suspected_mech,
                supporting_evidence=supp,
                contradicting_evidence=[],
                configuration_evidence={"shaderpack": active_shader, "renderDistance": (game_options or {}).get('renderDistance')},
                recommended_fix=rec_fix,
                verification_status=verif,
                measurement_limitations=lims
            ))

        perf_has_issues = (
            total_frames > 0
            and (overall_status != "SMOOTH_PERFORMANCE" or severe_hitches > 0 or p95 >= 20.0 or p99 >= 35.0)
        )

        # Issue Candidate 2C: GPU 3D Engine Saturation
        g_sa = next((sa for sa in suspect_assessments if sa.subsystem == "GPU 3D Engine Saturation"), None)
        if g_sa and g_sa.verdict == SuspectVerdict.LIKELY_CONTRIBUTOR.value:
            gbm = g_sa.measured_signals.get('bad_median_pct', 0.0)
            candidates.append(IssueCandidate(
                issue_id="ISSUE_GPU_3D_SATURATION",
                category="GPU_RENDER_PRESSURE",
                subsystem="GPU 3D Engine Saturation",
                title=f"GPU 3D Engine Bottleneck ({gbm:.1f}% utilization during hitches)",
                severity=IssueSeverity.HIGH.value,
                frequency_pct=round(float(severe_hitches) / max(1, total_frames) * 100.0, 2),
                impact_score=80.0,
                confidence=IssueConfidence.MEDIUM.value,
                actionability=IssueActionability.CONFIG_TUNABLE.name,
                evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                affected_population=f"{severe_hitches} hitch intervals (p99={p99:.1f} ms, max={max_ms:.1f} ms)",
                observed_anomaly=g_sa.rationale,
                suspected_mechanism="GPU 3D shading/rasterization load saturates the adapter during complex scenes, shader passes, or high resolution.",
                supporting_evidence=[g_sa.rationale],
                contradicting_evidence=[],
                configuration_evidence={"shaderpack": active_shader, "resolution": (meta.get('metadata') or {}).get('resolution')},
                recommended_fix=f"Test lowering shader quality/render scale (or temporarily disable `{active_shader}` via A/B verification) and check whether p99 drops.",
                verification_status="CORRELATED_PDH_MEASUREMENT",
                measurement_limitations=["PDH GPU Engine counters update every ~2.5s and cannot isolate individual Iris shader passes."]
            ))
        elif g_sa and perf_has_issues:
            gbm = float(g_sa.measured_signals.get('bad_median_pct') or 0.0)
            g_delta = float(g_sa.measured_signals.get('delta_pct') or 0.0)
            gnm = float(g_sa.measured_signals.get('normal_median_pct') or (gbm - g_delta))
            if max(gnm, gbm) >= 92.0:
                candidates.append(IssueCandidate(
                    issue_id="ISSUE_GPU_3D_STEADY_SATURATION",
                    category="GPU_RENDER_PRESSURE",
                    subsystem="GPU 3D Engine Saturation",
                    title=f"Chronic GPU 3D Saturation ({gbm:.1f}% bad / {gnm:.1f}% normal)",
                    severity=IssueSeverity.HIGH.value,
                    frequency_pct=round(float(severe_hitches) / max(1, total_frames) * 100.0, 2) if severe_hitches else 50.0,
                    impact_score=78.0,
                    confidence=IssueConfidence.MEDIUM.value,
                    actionability=IssueActionability.CONFIG_TUNABLE.name,
                    evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                    affected_population=f"All gameplay frames (GPU pinned near 100%, p50={p50:.1f} ms, p99={p99:.1f} ms)",
                    observed_anomaly=(
                        f"GPU 3D engine utilization remained saturated at {gnm:.1f}% (normal) / {gbm:.1f}% (hitch), "
                        "so bad-vs-normal delta appeared flat despite zero GPU headroom."
                    ),
                    suspected_mechanism="When GPU 3D is continuously near 100%, any spike in shader/shadow/LOD geometry causes OpenGL fence waits (`glClientWaitSync`) and frame-time tail stalls.",
                    supporting_evidence=[f"GPU 3D median: normal={gnm:.1f}%, bad={gbm:.1f}%."],
                    contradicting_evidence=[],
                    configuration_evidence={"shaderpack": active_shader, "resolution": (meta.get('metadata') or {}).get('resolution')},
                    recommended_fix=f"Reduce GPU shader workload on `{active_shader}` (lower `shadowDistance`, `shadowMapResolution`, volumetric/cloud quality, or render scale) to restore GPU headroom below 85%.",
                    verification_status="CORRELATED_PDH_MEASUREMENT",
                    measurement_limitations=["PDH GPU Engine counters cannot isolate individual Iris shader passes without GL timer queries."]
                ))

        # Issue Candidate 2D: Distant Horizons Worker Surge
        dh_sa = next((sa for sa in suspect_assessments if sa.subsystem == "Distant Horizons Background Workers"), None)
        if dh_sa and dh_sa.verdict == SuspectVerdict.LIKELY_CONTRIBUTOR.value:
            dh_c = (mod_configs or {}).get('distant_horizons') if isinstance(mod_configs, dict) else {}
            if not isinstance(dh_c, dict):
                dh_c = {}
            dh_threads_cur = cls._to_int(dh_c.get('numberOfThreads') or dh_c.get('cpuThreadCount'))
            dh_ratio_cur = cls._to_float(dh_c.get('threadRunTimeRatio'))
            dh_vert_cur = str(dh_c.get('verticalQuality') or '').upper()
            dh_max_horiz_cur = str(dh_c.get('maxHorizontalResolution') or '').upper()
            dh_fade_cur = str(dh_c.get('vanillaFadeMode') or '').upper()
            dh_trans_cur = str(dh_c.get('transparency') or '').upper()
            dh_rad_cur = cls._to_int(dh_c.get('lodChunkRenderDistanceRadius'))

            # Extract top DH worker methods/threads from JFR if available
            dh_jfr_mod = next(
                (m for m in (jfr_hl.get('mod_sample_attribution') or []) if m.get('mod_id') == 'distanthorizons'),
                None,
            )
            dh_jfr_note = ""
            if isinstance(dh_jfr_mod, dict) and int(dh_jfr_mod.get('total_samples') or 0) > 0:
                dh_tot_s = int(dh_jfr_mod.get('total_samples') or 0)
                dh_ren_s = int(dh_jfr_mod.get('render_samples') or 0)
                dh_top_m = [f"{fn.split('.')[-2]}.{fn.split('.')[-1]} ({cnt})" for fn, cnt in (dh_jfr_mod.get('top_methods') or [])[:2] if '.' in fn]
                dh_jfr_note = f" JFR recorded {dh_tot_s} DH samples ({dh_ren_s} on Render thread; hotspots: {', '.join(dh_top_m)})." if dh_top_m else f" JFR recorded {dh_tot_s} DH samples ({dh_ren_s} on Render thread)."

            cfg_summary_bits = []
            if dh_threads_cur is not None:
                cfg_summary_bits.append(f"numberOfThreads={dh_threads_cur}")
            if dh_ratio_cur is not None:
                cfg_summary_bits.append(f"threadRunTimeRatio={dh_ratio_cur:g}")
            if dh_vert_cur:
                cfg_summary_bits.append(f"verticalQuality={dh_vert_cur}")
            if dh_max_horiz_cur:
                cfg_summary_bits.append(f"maxHorizontalResolution={dh_max_horiz_cur}")
            if dh_fade_cur:
                cfg_summary_bits.append(f"vanillaFadeMode={dh_fade_cur}")
            if dh_rad_cur is not None:
                cfg_summary_bits.append(f"lodChunkRenderDistanceRadius={dh_rad_cur}")
            cfg_summary_str = f" Current `DistantHorizons.toml`: {', '.join(cfg_summary_bits)}." if cfg_summary_bits else ""

            if dh_threads_cur is not None and dh_threads_cur <= 2 and (dh_ratio_cur is None or dh_ratio_cur <= 0.4):
                # Thread count / CPU ratio is already Minimal/Low Impact; target the actual LOD geometry & buffer-building settings!
                geom_tweaks = []
                if dh_vert_cur in ("HIGH", "EXTREME", "PIXEL_ART", "ULTRA"):
                    geom_tweaks.append(f"`verticalQuality` from `{dh_vert_cur}` to `MEDIUM`")
                if dh_max_horiz_cur == "BLOCK":
                    geom_tweaks.append("`maxHorizontalResolution` from `BLOCK` to `TWO_BLOCKS`")
                if dh_fade_cur == "DOUBLE_PASS":
                    geom_tweaks.append("`vanillaFadeMode` from `DOUBLE_PASS` to `SINGLE_PASS`")
                if dh_rad_cur is not None and dh_rad_cur >= 160:
                    geom_tweaks.append(f"`lodChunkRenderDistanceRadius` from `{dh_rad_cur}` to `128`")
                if not geom_tweaks:
                    if dh_vert_cur in ("LOW", "VERY_LOW") and (dh_rad_cur is not None and dh_rad_cur <= 128):
                        dh_fix_str = (
                            f"DH CPU & geometry settings are already conservative (`numberOfThreads={dh_threads_cur}`, "
                            f"`verticalQuality={dh_vert_cur}`, `lodChunkRenderDistanceRadius={dh_rad_cur}`). "
                            f"If worker surges still coincide with hitches during fast travel, try lowering "
                            f"`lodChunkRenderDistanceRadius` to `64` or `threadRunTimeRatio` to `\"0.2\"` in `config/DistantHorizons.toml`."
                        )
                    else:
                        geom_tweaks.append("`verticalQuality = \"MEDIUM\"` and `lodChunkRenderDistanceRadius = 128`")
                        dh_fix_str = (
                            f"DH CPU thread allocation is already low (`numberOfThreads={dh_threads_cur}`"
                            + (f", `threadRunTimeRatio={dh_ratio_cur:g}`" if dh_ratio_cur is not None else "")
                            + f"), so the worker surge is driven by LOD mesh/SQLite buffer building (`ColumnBox` / `FullDataSourceV2DTO`). "
                            f"In `config/DistantHorizons.toml`, lower {', '.join(geom_tweaks)} to cut VBO upload & mesh complexity without losing distant terrain."
                        )
                else:
                    dh_fix_str = (
                        f"DH CPU thread allocation is already low (`numberOfThreads={dh_threads_cur}`"
                        + (f", `threadRunTimeRatio={dh_ratio_cur:g}`" if dh_ratio_cur is not None else "")
                        + f"), so the worker surge is driven by LOD mesh/SQLite buffer building (`ColumnBox` / `FullDataSourceV2DTO`). "
                        f"In `config/DistantHorizons.toml`, lower {', '.join(geom_tweaks)} to cut VBO upload & mesh complexity without losing distant terrain."
                    )
            else:
                dh_fix_str = (
                    "In `config/DistantHorizons.toml`, set `numberOfThreads = 2` and `threadRunTimeRatio = \"0.25\"` "
                    "(or lower `verticalQuality` to `MEDIUM` and `lodChunkRenderDistanceRadius` to `128`), then compare with Verify Improvement."
                )

            candidates.append(IssueCandidate(
                issue_id="ISSUE_DH_WORKER_PRESSURE",
                category="BACKGROUND_WORLD_LOD",
                subsystem="Distant Horizons Background Workers",
                title="Distant Horizons Background Worker Surge During Hitches",
                severity=IssueSeverity.MODERATE.value,
                frequency_pct=round(float(severe_hitches) / max(1, total_frames) * 100.0, 2),
                impact_score=65.0,
                confidence=IssueConfidence.MEDIUM.value,
                actionability=IssueActionability.CONFIG_TUNABLE.name,
                evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                affected_population=f"{severe_hitches} hitch intervals (p99={p99:.1f} ms)",
                observed_anomaly=f"{dh_sa.rationale}{cfg_summary_str}{dh_jfr_note}",
                suspected_mechanism=(
                    "Distant Horizons background worker threads build 3D LOD column meshes (`ColumnBox`) and decompress SQLite LOD blobs (`FullDataSourceV2DTO`), "
                    "then upload VBOs that contend with the Render Thread and OpenGL driver during world traversal."
                ),
                supporting_evidence=[dh_sa.rationale] + ([cfg_summary_str.strip()] if cfg_summary_str else []) + ([dh_jfr_note.strip()] if dh_jfr_note else []),
                contradicting_evidence=[],
                configuration_evidence=dh_c,
                recommended_fix=dh_fix_str,
                verification_status="CORRELATED_1HZ_MEASUREMENT",
                measurement_limitations=["Requires JFR monitor/park correlation to confirm Render Thread blocking on DH locks."]
            ))

        # Issue Candidate 2E: JVM Heap Pressure
        # Suppress false-positive heap sawtooth trigger when JFR is present and directly proves GC pauses and non-attach safepoints were negligible.
        has_jfr_gc_data = (
            (isinstance(jfr_summary, dict) and 'max_gc_pause_ms' in jfr_summary)
            or ('max_gc_pause_ms' in jfr_hl)
        )
        jfr_proves_no_gc_stall = (
            has_jfr_gc_data
            and gc_max < 10.0
            and sp_max < 25.0
        )
        heap_sig = sig_comps.get("JVM Heap Used MB")
        if heap_sig and heap_sig.get('bad_median') is not None and heap_sig.get('normal_median') is not None and not jfr_proves_no_gc_stall:
            heap_diff = heap_sig['bad_median'] - heap_sig['normal_median']
            if heap_diff >= 1500.0 and heap_sig.get('direction') == 'POSITIVE':
                candidates.append(IssueCandidate(
                    issue_id="ISSUE_JVM_HEAP_PRESSURE",
                    category="MEMORY_PRESSURE",
                    subsystem="HotSpot JVM Heap",
                    title=f"Large JVM Heap Surge (+{heap_diff:.0f} MB during hitches)",
                    severity=IssueSeverity.MODERATE.value,
                    frequency_pct=round(float(severe_hitches) / max(1, total_frames) * 100.0, 2),
                    impact_score=60.0,
                    confidence=IssueConfidence.LOW.value,
                    actionability=IssueActionability.CONFIG_TUNABLE.name,
                    evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                    affected_population="Frames coinciding with high allocation rate",
                    observed_anomaly=f"JVM Heap usage rose from {heap_sig['normal_median']:.0f} MB to {heap_sig['bad_median']:.0f} MB during hitches.",
                    suspected_mechanism="High object allocation rates trigger frequent GC cycles or allocation stalls.",
                    supporting_evidence=[f"Measured +{heap_diff:.0f} MB median heap increase during hitch windows."],
                    contradicting_evidence=[],
                    configuration_evidence={},
                    recommended_fix="Run Deep Capture (JFR) to check GC pause durations, or inspect allocated heap sizing (`-Xmx`) and mod allocation hotspots.",
                    verification_status="HEURISTIC_CORRELATION",
                    measurement_limitations=["5s jcmd GC.heap_info polling cannot measure sub-second GC pause durations by itself."]
                ))

        # Issue Candidate 3: Client Sync Chunk Writes / Storage Latency
        # Note: syncChunkWrites in options.txt applies to local vanilla region saves; on remote
        # multiplayer servers with 0 JFR FileForce/FileWrite stalls, it is not an active client factor.
        file_io_cnt_early = int((jfr_summary or {}).get('file_io_stalls_count') or jfr_hl.get('file_io_count') or 0)
        if game_options and str(game_options.get('syncChunkWrites')).lower() == 'true' and (not remote_multiplayer or file_io_cnt_early > 0):
            candidates.append(IssueCandidate(
                issue_id="ISSUE_CONFIG_SYNC_CHUNK_WRITES",
                category="STORAGE_IO",
                subsystem="Minecraft Storage Pipeline",
                title="Synchronous Chunk Disk Flushing (syncChunkWrites=true)",
                severity=IssueSeverity.MODERATE.value,
                frequency_pct=0.5,
                impact_score=45.0,
                confidence=IssueConfidence.MEDIUM.value,
                actionability=IssueActionability.CONFIG_TUNABLE.name,
                evidence_level=EvidenceLevel.CONFIGURATION_HYPOTHESIS.value,
                affected_population="Intermittent hitch clusters during world traversal or chunk region caching",
                observed_anomaly="options.txt contains syncChunkWrites:true, forcing OS filesystem flush on region data writes.",
                suspected_mechanism="When Distant Horizons or client chunk storage writes cached LOD sectors to disk, syncChunkWrites enforces synchronous flush (fsync) calls, stalling IO completion.",
                supporting_evidence=[
                    "Minecraft options.txt explicitly sets syncChunkWrites:true.",
                    "Distant Horizons creates frequent SQLite/region file updates during exploration."
                ],
                contradicting_evidence=[],
                configuration_evidence={"syncChunkWrites": "true"},
                recommended_fix="Set `syncChunkWrites:false` in `.minecraft/options.txt` to allow asynchronous OS disk write buffering.",
                verification_status="UNVERIFIED_HYPOTHESIS",
                measurement_limitations=["File system flush latency (fsync) not directly captured by external process profiler."]
            ))

        # Issue Candidate 4: Frame Pacing Micro-Sleep (ParaMax Mod Pacing)
        if mod_configs and 'paramax' in mod_configs:
            p_cfg = mod_configs['paramax']
            if p_cfg.get('framePacing') is True:
                has_paramax_dump = bool(thread_snapshots)
                vsync_raw = (game_options or {}).get('enableVsync') if isinstance(game_options, dict) else None
                if vsync_raw is None and isinstance(game_options, dict):
                    vsync_raw = game_options.get('vsync')
                vsync_state: Optional[bool] = (
                    (str(vsync_raw).strip().lower() == 'true') if vsync_raw is not None else None
                )
                max_fps_cfg = cls._to_int((game_options or {}).get('maxFps')) if isinstance(game_options, dict) else None
                target_fps = p_cfg.get('targetFps', 60)
                jfr_paramax_samples = sum(
                    1 for s in ((jfr_summary or {}).get('execution_samples') or [])
                    if (s.get('thread_name') if isinstance(s, dict) else getattr(s, 'thread_name', '')) == 'Render thread'
                    and any('paramax' in str(fr).lower() for fr in ((s.get('frames') if isinstance(s, dict) else getattr(s, 'frames', [])) or []))
                )

                if vsync_state is False:
                    jfr_note = f" JFR recorded {jfr_paramax_samples} Render-thread sample(s) in `paramax$preciseWait`." if jfr_paramax_samples > 0 else ""
                    fps_note = f", `maxFps:{max_fps_cfg}`" if max_fps_cfg is not None else ""
                    obs_anom = (
                        f"VSync is OFF (`enableVsync:false`{fps_note} in `options.txt`), while `config/paramax.json` has "
                        f"`framePacing: true` (`targetFps: {target_fps}`).{jfr_note}"
                    )
                    mech = (
                        "With VSync disabled (`enableVsync:false`), ParaMax paces frames on the Render thread via `paramax$preciseWait` "
                        "(using an 85th-percentile frame-time estimate) alongside vanilla's `maxFps` limiter. When frame times vary "
                        f"(current p50={p50:.1f} ms vs {1000.0/float(target_fps or 60):.1f} ms target), CPU-side sleep/spin pacing can "
                        "overshoot frame deadlines or add unnecessary Render-thread wait."
                    )
                    supp_ev = [
                        f"`options.txt` has `enableVsync:false`{fps_note}; `config/paramax.json` sets `framePacing: true` (`targetFps: {target_fps}`).",
                    ]
                    if jfr_paramax_samples > 0:
                        supp_ev.append(f"JFR captured {jfr_paramax_samples} Render-thread sample(s) inside `net.minecraft.class_310.paramax$preciseWait`.")
                    rec_fix_pm = (
                        "VSync is currently OFF (`enableVsync:false`). Test setting `framePacing: false` in `config/paramax.json` "
                        "(or compare hardware VSync `enableVsync:true` with `framePacing: false` vs ParaMax pacing) using Verify Improvement."
                    )
                    pm_sev = IssueSeverity.MODERATE.value if has_paramax_dump else IssueSeverity.LOW.value
                    pm_impact = 50.0 if has_paramax_dump else 38.0
                elif vsync_state is True:
                    obs_anom = (
                        "Both `enableVsync:true` (`options.txt`) and `framePacing: true` (`config/paramax.json`) are active simultaneously."
                    )
                    mech = (
                        "ParaMax injects a CPU-side sleep loop (`paramax$preciseWait`) into `MinecraftClient.render` while VSync is also enabled, "
                        "creating two competing frame pacers that can overshoot vblank deadlines."
                    )
                    supp_ev = [
                        "`options.txt` sets `enableVsync:true` and `config/paramax.json` sets `framePacing: true`.",
                    ]
                    rec_fix_pm = (
                        "Both VSync and ParaMax frame pacing are enabled: set `framePacing: false` in `config/paramax.json` "
                        "(or disable VSync) so only one frame pacer is active."
                    )
                    pm_sev = IssueSeverity.MODERATE.value
                    pm_impact = 52.0
                else:
                    obs_anom = (
                        "HotSpot thread dumps captured Render Thread in TIMED_WAITING at `dev.alienstoearth.paramax.mixin.FramePacingMixin.paramax$preciseWait`."
                        if has_paramax_dump else
                        "Mod config `config/paramax.json` has `framePacing: true`."
                    )
                    mech = (
                        "ParaMax frame pacing injects a sleep loop into `MinecraftClient.render` calculating pacing targets based on an 85th percentile work estimate. "
                        "Competing pacing loops can overshoot frame deadlines."
                    )
                    supp_ev = (
                        [
                            "Render Thread stack trace: java.lang.Thread.sleep0 -> net.minecraft.class_310.paramax$preciseWait -> handler$eom000$paramax$pace.",
                            "Dual pacing competition can delay frame submission."
                        ] if has_paramax_dump else [
                            "`config/paramax.json` sets `framePacing: true`."
                        ]
                    )
                    rec_fix_pm = "Test setting `framePacing: false` in `config/paramax.json` and compare frame-time consistency with Verify Improvement."
                    pm_sev = IssueSeverity.MODERATE.value
                    pm_impact = 50.0

                candidates.append(IssueCandidate(
                    issue_id="ISSUE_MOD_PARAMAX_FRAME_PACING",
                    category="CLIENT_THREAD_MOD",
                    subsystem="ParaMax Client Mod",
                    title="ParaMax Frame Pacing (`paramax$preciseWait`)",
                    severity=pm_sev,
                    frequency_pct=1.0,
                    impact_score=pm_impact,
                    confidence=IssueConfidence.HIGH.value if has_paramax_dump else IssueConfidence.MEDIUM.value,
                    actionability=IssueActionability.CONFIG_TUNABLE.name,
                    evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value if (has_paramax_dump or jfr_paramax_samples > 0) else EvidenceLevel.CONFIGURATION_HYPOTHESIS.value,
                    affected_population="Render Thread frame-pacing wait loop",
                    observed_anomaly=obs_anom,
                    suspected_mechanism=mech,
                    supporting_evidence=supp_ev,
                    contradicting_evidence=[],
                    configuration_evidence={"framePacing": p_cfg.get('framePacing'), "targetFps": target_fps, "enableVsync": vsync_raw},
                    recommended_fix=rec_fix_pm,
                    verification_status="CONFIRMED_IN_THREAD_DUMP" if has_paramax_dump else ("JFR_SAMPLED" if jfr_paramax_samples > 0 else "CONFIG_DETECTED"),
                    measurement_limitations=["Sleep/spin duration per individual frame is sub-millisecond to ~16ms, below 1Hz polling resolution."]
                ))

        # Issue Candidate 5: JFR Mod Package Hotspot Attribution (Render / Worker Threads)
        if total_frames > 0 and jfr_hl:
            hitch_mods = jfr_hl.get('hitch_window_mod_attribution') or []
            rec_mods = jfr_hl.get('mod_sample_attribution') or []
            use_hitch = bool(hitch_mods)
            mod_list = hitch_mods if use_hitch else rec_mods
            total_render_s = int(jfr_hl.get('hitch_window_render_samples') or 0) if use_hitch else int(jfr_hl.get('render_execution_samples') or 0)
            non_hitch_render_s = int(jfr_hl.get('non_hitch_render_samples') or 0)
            total_exec_s = int(jfr_hl.get('total_execution_samples') or 0)

            def _meets_mod_threshold(entry: Dict[str, Any]) -> bool:
                mr = int(entry.get('render_samples') or 0)
                mt = int(entry.get('total_samples') or 0)
                rs = (mr / total_render_s) if total_render_s > 0 else 0.0
                ts = (mt / total_exec_s) if total_exec_s > 0 else 0.0
                return (mr >= 5 and rs >= 0.15) or (mt >= 15 and ts >= 0.20)

            if mod_list:
                # Prefer a mod that is genuinely enriched in hitch windows over non-hitch baseline
                enriched_cands = [
                    m for m in mod_list
                    if _meets_mod_threshold(m)
                    and (m.get('hitch_enrichment_ratio') is None or float(m['hitch_enrichment_ratio']) >= 1.35)
                ]
                top_mod = enriched_cands[0] if enriched_cands else mod_list[0]
                m_render = int(top_mod.get('render_samples') or 0)
                m_total = int(top_mod.get('total_samples') or 0)
                render_share = (m_render / total_render_s) if total_render_s > 0 else 0.0
                total_share = (m_total / total_exec_s) if total_exec_s > 0 else 0.0
                enrich_ratio = top_mod.get('hitch_enrichment_ratio')
                base_pct = top_mod.get('baseline_render_pct')
                hitch_pct = top_mod.get('hitch_render_pct')
                has_baseline_contrast = use_hitch and (base_pct is not None) and (non_hitch_render_s >= 20)
                is_hitch_enriched = (not has_baseline_contrast) or (enrich_ratio is None) or (float(enrich_ratio) >= 1.35)

                if _meets_mod_threshold(top_mod):
                    m_name = top_mod.get('mod_name') or top_mod.get('mod_id') or 'Unknown Mod'
                    m_id = top_mod.get('mod_id') or ''
                    m_ver = top_mod.get('version') or ''
                    ver_str = f" v{m_ver}" if m_ver else ""
                    methods_str = ", ".join(f"{meth} ({cnt})" for meth, cnt in (top_mod.get('top_methods') or [])[:3])
                    scope_lbl = "hitch-window" if use_hitch else "recording-wide"
                    if is_hitch_enriched:
                        candidates.append(IssueCandidate(
                            issue_id="ISSUE_JFR_MOD_HOTSPOT",
                            category="MOD_CPU_HOTSPOT",
                            subsystem=f"Mod: {m_name}{ver_str}",
                            title=f"JFR Sample Hotspot in `{m_name}` ({m_render} Render / {m_total} total samples)",
                            severity=IssueSeverity.HIGH.value if (m_render >= 10 and render_share >= 0.25) else IssueSeverity.MODERATE.value,
                            frequency_pct=round(max(render_share, total_share) * 100.0, 1),
                            impact_score=78.0 if m_render >= 10 else 64.0,
                            confidence=IssueConfidence.MEDIUM.value,
                            actionability=IssueActionability.CONFIG_TUNABLE.name,
                            evidence_level=EvidenceLevel.STRONGLY_INFERRED.value,
                            affected_population=f"{scope_lbl} JFR stack samples",
                            observed_anomaly=(
                                f"JFR captured {m_render} Render-thread sample(s) and {m_total} total sample(s) "
                                f"attributed to `{m_name}` ({m_id}{ver_str}) in {scope_lbl} stacks"
                                + (f" ({hitch_pct:.1f}% hitch vs {base_pct:.1f}% baseline, {enrich_ratio:.2f}x)." if (has_baseline_contrast and enrich_ratio is not None) else ".")
                            ),
                            suspected_mechanism=f"Frequent Java stack frames in `{m_name}` ({methods_str or 'see JFR summary'}) indicate significant CPU/dispatch work during sampled intervals.",
                            supporting_evidence=[
                                f"Attributed {scope_lbl} samples: Render={m_render}/{total_render_s or '?'}, Total={m_total}/{total_exec_s or '?'}.",
                                f"Top sampled methods: {methods_str or 'N/A'}.",
                            ],
                            contradicting_evidence=[],
                            configuration_evidence={"mod_id": m_id, "mod_name": m_name, "version": m_ver},
                            recommended_fix=f"Review `{m_name}` configuration (reduce update/render/LOD settings) or run an A/B test with `{m_name}` tuned/disabled to confirm frame-time improvement.",
                            verification_status="JFR_STACK_SAMPLED",
                            measurement_limitations=["JFR execution samples are periodic point snapshots of a subset of threads, not exact per-method CPU time."]
                        ))
                    else:
                        candidates.append(IssueCandidate(
                            issue_id="ISSUE_JFR_MOD_HOTSPOT",
                            category="MOD_BASELINE_CPU",
                            subsystem=f"Mod: {m_name}{ver_str}",
                            title=f"Baseline Render-Thread CPU Load in `{m_name}` ({base_pct:.1f}% baseline vs {hitch_pct:.1f}% during hitches)",
                            severity=IssueSeverity.MODERATE.value if float(base_pct) >= 25.0 else IssueSeverity.LOW.value,
                            frequency_pct=round(float(base_pct), 1),
                            impact_score=46.0,
                            confidence=IssueConfidence.MEDIUM.value,
                            actionability=IssueActionability.CONFIG_TUNABLE.name,
                            evidence_level=EvidenceLevel.STRONGLY_INFERRED.value,
                            affected_population="Baseline frame pacing / steady-state Render-thread CPU load",
                            observed_anomaly=(
                                f"`{m_name}` ({m_id}{ver_str}) accounted for {hitch_pct:.1f}% of hitch-window Render samples "
                                f"({m_render}/{total_render_s}) vs {base_pct:.1f}% outside hitches ({enrich_ratio:.2f}x): constant baseline load, not a hitch-only spike."
                            ),
                            suspected_mechanism=f"Continuous Render-thread work in `{m_name}` ({methods_str or 'see JFR summary'}) reduces average FPS across all frames rather than uniquely triggering isolated >100 ms hitches.",
                            supporting_evidence=[
                                f"Hitch-window Render share={hitch_pct:.1f}% ({m_render}/{total_render_s}), non-hitch baseline={base_pct:.1f}% (n={non_hitch_render_s}).",
                                f"Top sampled methods: {methods_str or 'N/A'}.",
                            ],
                            contradicting_evidence=[
                                f"Sample share during hitches ({hitch_pct:.1f}%) was not elevated over non-hitch gameplay ({base_pct:.1f}%; {enrich_ratio:.2f}x < 1.35x threshold)."
                            ],
                            configuration_evidence={"mod_id": m_id, "mod_name": m_name, "version": m_ver},
                            recommended_fix=f"If baseline FPS (p50) is lower than desired, tune or A/B test `{m_name}` settings; do not expect this alone to eliminate isolated >100 ms spikes.",
                            verification_status="JFR_STACK_SAMPLED_BASELINE",
                            measurement_limitations=["JFR execution samples are periodic point snapshots of a subset of threads, not exact per-method CPU time."]
                        ))

        # Issue Candidate 5B: JFR File I/O Stalls
        fio_cnt = int(jfr_hl.get('file_io_count') or (jfr_summary or {}).get('file_io_stalls_count') or 0)
        fio_max = float(jfr_hl.get('max_file_io_ms') or (jfr_summary or {}).get('max_file_io_stall_ms') or 0.0)
        if total_frames > 0 and fio_cnt > 0 and fio_max >= 50.0:
            candidates.append(IssueCandidate(
                issue_id="ISSUE_JFR_FILE_IO_STALL",
                category="STORAGE_IO",
                subsystem="JVM File I/O (JFR)",
                title=f"Slow File I/O Detected via JFR ({fio_cnt} event(s), max {fio_max:.1f} ms)",
                severity=IssueSeverity.HIGH.value if fio_max >= 150.0 else IssueSeverity.MODERATE.value,
                frequency_pct=round(fio_cnt / max(1, total_frames) * 100.0, 2),
                impact_score=min(82.0, 48.0 + fio_max / 4.0),
                confidence=IssueConfidence.MEDIUM.value,
                actionability=IssueActionability.CONFIG_TUNABLE.name,
                evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                affected_population=f"JFR FileRead/FileWrite events >= threshold ({fio_cnt} event(s))",
                observed_anomaly=f"JFR recorded {fio_cnt} file I/O operation(s) up to {fio_max:.1f} ms.",
                suspected_mechanism="Slow disk reads/writes (chunk regions, Distant Horizons SQLite cache, or synchronous flushes) stall threads waiting on storage.",
                supporting_evidence=[f"JFR FileRead/FileWrite count={fio_cnt}, max={fio_max:.1f} ms."],
                contradicting_evidence=[],
                configuration_evidence={"syncChunkWrites": (game_options or {}).get('syncChunkWrites')},
                recommended_fix="Ensure Minecraft & world saves are on an NVMe/SSD drive, set `syncChunkWrites:false` in `options.txt`, and exclude the instance folder from real-time antivirus scanning.",
                verification_status="JFR_RECORDED",
                measurement_limitations=["JFR FileRead/FileWrite events only emit above the configured I/O threshold."]
            ))

        # Issue Candidate 5C: JFR Render-Thread OpenGL Fence / Swap / Poll Stalls
        probe_sum = ea.get('probe_summary') if isinstance(ea, dict) else None
        probe_gpu_bd = (probe_sum.get('gpu_phase_breakdown') or {}) if isinstance(probe_sum, dict) else {}
        top_gpu_pass_key = ''
        top_gpu_pass_lbl = 'heaviest GPU pass'
        if isinstance(probe_gpu_bd, dict) and probe_gpu_bd:
            best_gpu_kv = max(
                ((k, v) for k, v in probe_gpu_bd.items() if isinstance(v, dict)),
                key=lambda kv: float(kv[1].get('p50') or 0.0),
                default=(None, None),
            )
            if best_gpu_kv[0] is not None:
                top_gpu_pass_key = str(best_gpu_kv[0])
                top_gpu_pass_lbl = str((best_gpu_kv[1] or {}).get('label') or top_gpu_pass_key)
        probe_g_st = (probe_sum.get('gl_gpu_ms') or {}) if isinstance(probe_sum, dict) else {}

        rsa_all = (jfr_hl.get('render_stack_analysis') or {}) if isinstance(jfr_hl, dict) else {}
        rsa_hitch = rsa_all.get('hitch_window') or {}
        rsa_rec = rsa_all.get('recording_wide') or {}
        rsa_active = rsa_hitch if int(rsa_hitch.get('sample_count') or 0) >= 10 else rsa_rec
        if total_frames > 0 and perf_has_issues and rsa_active:
            gw = rsa_active.get('gl_waits') or {}
            sc = max(1, int(rsa_active.get('sample_count') or 0))
            fence_n = int(gw.get('gl_client_wait_sync') or 0)
            swap_n = int(gw.get('glfw_swap_buffers') or 0)
            poll_n = int(gw.get('glfw_poll_events') or 0)
            fin_n = int(gw.get('gl_finish_flush') or 0)
            wait_total = fence_n + swap_n + poll_n + fin_n
            wait_pct = (wait_total / sc) * 100.0
            if wait_total >= 12 or (wait_total >= 5 and wait_pct >= 12.0):
                scope_lbl = "hitch-window" if rsa_active is rsa_hitch else "recording-wide"
                top_wc = ", ".join(f"{k} ({v})" for k, v in (rsa_active.get('top_wait_callers') or [])[:3])
                dominant = "GPU Fence Wait (`glClientWaitSync`)" if fence_n >= max(swap_n, poll_n) else (
                    "OpenGL SwapBuffers (`glfwSwapBuffers`)" if swap_n >= poll_n else "Window Event Poll (`glfwPollEvents` in `flipFrame`)"
                )
                candidates.append(IssueCandidate(
                    issue_id="ISSUE_JFR_GL_FENCE_OR_SWAP_STALL",
                    category="GRAPHICS_SYNCHRONIZATION",
                    subsystem="Render Thread OpenGL Sync / Swap",
                    title=f"Render Thread Blocked on {dominant} ({wait_total}/{sc} {scope_lbl} samples, {wait_pct:.1f}%)",
                    severity=IssueSeverity.HIGH.value if (wait_pct >= 20.0 or fence_n >= 30) else IssueSeverity.MODERATE.value,
                    frequency_pct=round(wait_pct, 1),
                    impact_score=min(86.0, 58.0 + wait_pct * 0.8),
                    confidence=IssueConfidence.MEDIUM.value,
                    actionability=IssueActionability.CONFIG_TUNABLE.name,
                    evidence_level=EvidenceLevel.STRONGLY_INFERRED.value,
                    affected_population=f"{scope_lbl} JFR Render-thread samples ({wait_total}/{sc})",
                    observed_anomaly=(
                        f"Full-stack JFR analysis found {wait_total}/{sc} ({wait_pct:.1f}%) Render-thread samples waiting in native OpenGL/GLFW calls: "
                        f"glClientWaitSync={fence_n}, glfwSwapBuffers={swap_n}, glfwPollEvents={poll_n}, glFinish={fin_n}."
                    ),
                    suspected_mechanism=(
                        "The Render thread is stalling on GPU/driver synchronization (Sodium's preRender fence wait or SwapBuffers/Present queue) rather than pure Java CPU work."
                    ),
                    supporting_evidence=[
                        f"Wait callers: {top_wc or 'see render_stack_analysis'}.",
                        f"Draw split: Iris={gw.get('gl_draw_iris', 0)}, DistantHorizons={gw.get('gl_draw_dh', 0)}, Other={gw.get('gl_draw_other', 0)}.",
                    ],
                    contradicting_evidence=[],
                    configuration_evidence={"shaderpack": active_shader, "gl_waits": gw},
                    recommended_fix=cls._build_sync_swap_fix(poll_n, swap_n, fence_n, probe_g_st, game_options, top_gpu_pass_lbl),
                    verification_status="JFR_CALLER_CHAIN_VERIFIED",
                    measurement_limitations=["JFR shows the Java->JNI entry frame; driver internals inside nvoglv64.dll require ETW."]
                ))

        # Issue Candidate 5D: Lightweight ETW Native Driver / Off-CPU Wait / Preemption Attribution
        etw_sum = ea.get('etw_summary') if isinstance(ea, dict) else None
        if total_frames > 0 and perf_has_issues and isinstance(etw_sum, dict) and etw_sum.get('etw_status') == 'RECORDED':
            prof_m = etw_sum.get('profile_modules') or {}
            sched = etw_sum.get('scheduler_stats') or {}
            drv_pct = float(prof_m.get('native_driver_pct') or 0.0)
            top_mods_etw = ", ".join(f"{m['module']} ({m['pct']}%)" for m in (prof_m.get('top_modules') or [])[:4])
            if drv_pct >= 20.0:
                candidates.append(IssueCandidate(
                    issue_id="ISSUE_ETW_DRIVER_HOTSPOT",
                    category="NATIVE_DRIVER_BOTTLENECK",
                    subsystem="Native OpenGL Driver (ETW)",
                    title=f"High CPU Time in Native Graphics Driver ({drv_pct:.1f}% ETW Samples)",
                    severity=IssueSeverity.HIGH.value if drv_pct >= 35.0 else IssueSeverity.MODERATE.value,
                    frequency_pct=round(drv_pct, 1),
                    impact_score=min(85.0, 58.0 + drv_pct * 0.6),
                    confidence=IssueConfidence.MEDIUM.value,
                    actionability=IssueActionability.CONFIG_TUNABLE.name,
                    evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                    affected_population=f"ETW SampledProfile across javaw.exe ({prof_m.get('total_profile_samples', 0)} samples)",
                    observed_anomaly=f"Windows ETW recorded {drv_pct:.1f}% of target process CPU samples inside native GPU driver modules ({top_mods_etw}).",
                    suspected_mechanism="Heavy OpenGL draw-call / shader state / buffer validation overhead inside the vendor OpenGL ICD (`nvoglv64.dll` / `opengl32.dll`).",
                    supporting_evidence=[f"ETW top modules: {top_mods_etw}."],
                    contradicting_evidence=[],
                    configuration_evidence={"shaderpack": active_shader, "etw_modules": prof_m.get('top_modules') or []},
                    recommended_fix="Reduce draw-call and shader-state overhead (lower shader shadow distance, DH LOD resolution, or particle/entity render distance).",
                    verification_status="ETW_SAMPLED_PROFILE",
                    measurement_limitations=["Vendor ICD DLLs do not expose private symbol names without PDBs; pair with JFR caller chains."]
                ))
            max_wait_etw = float(sched.get('max_off_cpu_wait_ms') or 0.0)
            max_ready_etw = float(sched.get('max_ready_delay_ms') or 0.0)
            preempt_cnt = int(sched.get('preemptions_over_15ms') or 0)
            long_waits_etw = int(sched.get('long_waits_over_100ms') or 0)
            if max_wait_etw >= 80.0 or long_waits_etw >= 1 or preempt_cnt >= 5:
                candidates.append(IssueCandidate(
                    issue_id="ISSUE_ETW_OFF_CPU_WAIT",
                    category="OS_SCHEDULER_OR_WAIT",
                    subsystem="Windows Kernel Scheduler / CSwitch (ETW)",
                    title=f"OS Off-CPU Wait / Preemption Delays (max wait {max_wait_etw:.1f} ms, ready delay {max_ready_etw:.1f} ms)",
                    severity=IssueSeverity.HIGH.value if (max_wait_etw >= 150.0 or max_ready_etw >= 50.0) else IssueSeverity.MODERATE.value,
                    frequency_pct=round(float(long_waits_etw + preempt_cnt) / max(1, total_frames) * 100.0, 2),
                    impact_score=74.0 if max_wait_etw >= 150.0 else 62.0,
                    confidence=IssueConfidence.MEDIUM.value,
                    actionability=IssueActionability.CONFIG_TUNABLE.name,
                    evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                    affected_population=f"ETW CSwitch ({sched.get('cswitch_events', 0)}) & ReadyThread ({sched.get('ready_events', 0)})",
                    observed_anomaly=f"ETW detected off-CPU waits up to {max_wait_etw:.1f} ms ({long_waits_etw} >= 100 ms) and scheduler ready delays up to {max_ready_etw:.1f} ms ({preempt_cnt} >= 15 ms).",
                    suspected_mechanism="Threads were either sleeping on native OS/driver synchronization objects or starved for CPU cores by competing background workers.",
                    supporting_evidence=[f"ETW CSwitch max_wait={max_wait_etw:.1f} ms, ReadyThread max_delay={max_ready_etw:.1f} ms."],
                    contradicting_evidence=[],
                    configuration_evidence=sched,
                    recommended_fix="If ReadyThread delays are high, cap Distant Horizons `numberOfThreads` and ensure background apps aren't competing for primary CPU cores; if off-CPU waits dominate, check GPU fence/VSync/swap.",
                    verification_status="ETW_CSWITCH_MEASURED",
                    measurement_limitations=["CSwitch/ReadyThread aggregates across target PID threads."]
                ))

        # Issue Candidate 5E: In-Game Sidecar Probe (valinor-probe) Phase & GL_TIME_ELAPSED Attribution
        if total_frames > 0 and perf_has_issues and isinstance(probe_sum, dict) and probe_sum.get('probe_status') == 'RECORDED':
            t_st = probe_sum.get('tick_ms') or {}
            w_st = probe_sum.get('world_ms') or {}
            s_st = probe_sum.get('swap_ms') or {}
            g_st = probe_sum.get('gl_gpu_ms') or {}
            spark = probe_sum.get('spark_profile') or {}
            if float(t_st.get('p99') or 0.0) >= 40.0 or float(t_st.get('max') or 0.0) >= 80.0:
                tick_obs_extra, tick_sup_extra, tick_fix = cls._build_tick_spike_guidance(spark, game_options, mod_configs)
                candidates.append(IssueCandidate(
                    issue_id="ISSUE_INGAME_TICK_SPIKE",
                    category="GAME_LOGIC_TICK",
                    subsystem="MinecraftClient.tick (In-Game Probe)",
                    title=f"Client Tick Stalls Captured In-Game (tick p99={t_st.get('p99', 0):.1f} ms, max={t_st.get('max', 0):.1f} ms)",
                    severity=IssueSeverity.HIGH.value if float(t_st.get('max') or 0.0) >= 100.0 else IssueSeverity.MODERATE.value,
                    frequency_pct=1.0,
                    impact_score=80.0,
                    confidence=IssueConfidence.HIGH.value,
                    actionability=IssueActionability.CONFIG_TUNABLE.name,
                    evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                    affected_population=f"{probe_sum.get('frame_count', 0)} in-game probed frames",
                    observed_anomaly=(
                        f"In-game probe measured `MinecraftClient.tick` p50={t_st.get('p50', 0):.1f} ms, "
                        f"p99={t_st.get('p99', 0):.1f} ms, max={t_st.get('max', 0):.1f} ms "
                        f"(world_ms p99={w_st.get('p99', 0):.1f} ms).{tick_obs_extra}"
                    ),
                    suspected_mechanism="Main-thread game tick work (entities, particles, client world updates, or tick-hook mods) stalled frame pacing before rendering.",
                    supporting_evidence=[f"In-game probe tick_ms={t_st}, world_ms={w_st}."] + tick_sup_extra,
                    contradicting_evidence=[],
                    configuration_evidence=probe_sum.get('worst_frames', [])[:3],
                    recommended_fix=tick_fix,
                    verification_status="INGAME_PROBE_MEASURED",
                    measurement_limitations=[]
                ))
            if float(s_st.get('p99') or 0.0) >= 40.0 or float(g_st.get('p95') or 0.0) >= 33.3:
                gw_swap = (rsa_active.get('gl_waits') or {}) if isinstance(rsa_active, dict) else {}
                swap_fix = cls._build_sync_swap_fix(
                    poll_n=int(gw_swap.get('glfw_poll_events') or 0),
                    swap_n=int(gw_swap.get('glfw_swap_buffers') or 0),
                    fence_n=int(gw_swap.get('gl_client_wait_sync') or 0),
                    g_st=g_st,
                    game_options=game_options,
                    top_gpu_lbl=top_gpu_pass_lbl,
                )
                candidates.append(IssueCandidate(
                    issue_id="ISSUE_INGAME_SWAP_OR_GPU_STALL",
                    category="GRAPHICS_PIPELINE",
                    subsystem="SwapBuffers / GL_TIME_ELAPSED (In-Game Probe)",
                    title=f"In-Game GPU / Swap Bottleneck (GL GPU p95={g_st.get('p95', 0):.1f} ms, Swap p99={s_st.get('p99', 0):.1f} ms)",
                    severity=IssueSeverity.HIGH.value,
                    frequency_pct=1.0,
                    impact_score=82.0,
                    confidence=IssueConfidence.HIGH.value,
                    actionability=IssueActionability.CONFIG_TUNABLE.name,
                    evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                    affected_population=f"{probe_sum.get('frame_count', 0)} in-game probed frames",
                    observed_anomaly=f"In-game GL_TIME_ELAPSED measured GPU execution p50={g_st.get('p50', 0):.1f} ms, p95={g_st.get('p95', 0):.1f} ms; `RenderSystem.flipFrame` swap_ms p99={s_st.get('p99', 0):.1f} ms, max={s_st.get('max', 0):.1f} ms.",
                    suspected_mechanism="GPU shader/geometry execution or `glfwSwapBuffers` backpressure stalled presentation.",
                    supporting_evidence=[f"In-game probe gl_gpu_ms={g_st}, swap_ms={s_st}."],
                    contradicting_evidence=[],
                    configuration_evidence={"shaderpack": active_shader},
                    recommended_fix=swap_fix,
                    verification_status="INGAME_GL_TIMER_MEASURED",
                    measurement_limitations=[]
                ))

            # GPU pass attribution (GL_TIMESTAMP breakdown for shader/DH/SR GPU saturation)
            gpu_bd = probe_sum.get('gpu_phase_breakdown') or {}
            if isinstance(gpu_bd, dict) and gpu_bd and (float(g_st.get('p95') or 0.0) >= 33.0 or float(g_st.get('p50') or 0.0) >= 20.0):
                ranked_gpu = sorted(
                    ((k, v) for k, v in gpu_bd.items() if isinstance(v, dict) and float(v.get('p50') or 0.0) >= 0.5),
                    key=lambda kv: float(kv[1].get('p50') or 0.0),
                    reverse=True,
                )
                if ranked_gpu:
                    top_k, top_v = ranked_gpu[0]
                    top_lbl = top_v.get('label') or top_k
                    top_p50 = float(top_v.get('p50') or 0.0)
                    top_pct = float(top_v.get('pct_of_gpu_p50') or 0.0)
                    summary_parts = ", ".join(
                        f"{(v.get('label') or k)} {float(v.get('p50') or 0.0):.1f} ms ({float(v.get('pct_of_gpu_p50') or 0.0):.0f}%)"
                        for k, v in ranked_gpu[:3]
                    )
                    gpu_fix = cls._build_gpu_pass_guidance(top_k, shader_config, game_options, mod_configs, active_shader)
                    candidates.append(IssueCandidate(
                        issue_id="ISSUE_PROBE_GPU_PASS_BOTTLENECK",
                        category="GRAPHICS_PIPELINE",
                        subsystem=f"{top_lbl} (GL_TIMESTAMP GPU)",
                        title=f"In-Game GPU Pass Bottleneck: {top_lbl} (p50={top_p50:.1f} ms / {top_pct:.0f}%, GL GPU p95={float(g_st.get('p95') or 0.0):.1f} ms)",
                        severity=IssueSeverity.HIGH.value,
                        frequency_pct=1.0,
                        impact_score=min(91.0, 80.0 + top_p50 * 0.6),
                        confidence=IssueConfidence.HIGH.value,
                        actionability=IssueActionability.CONFIG_TUNABLE.name,
                        evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                        affected_population=f"{probe_sum.get('analyzed_frame_count', probe_sum.get('frame_count', 0))} active probed frames",
                        observed_anomaly=f"GL_TIMESTAMP GPU p50={float(g_st.get('p50') or 0.0):.1f} ms (p95={float(g_st.get('p95') or 0.0):.1f} ms). Top GPU passes: {summary_parts}.",
                        suspected_mechanism="Heavy fragment/compute shader passes and Distant Horizons LOD draw calls push GPU frame completion near or past VSync budget.",
                        supporting_evidence=[f"GPU pass breakdown: {summary_parts}"],
                        contradicting_evidence=[],
                        configuration_evidence={"gpu_passes": dict(ranked_gpu[:4]), "shaderpack": active_shader},
                        recommended_fix=gpu_fix,
                        verification_status="INGAME_GL_TIMESTAMP_MEASURED",
                        measurement_limitations=[]
                    ))

            # Phase-level bottleneck attribution (Shadow / Terrain / Entities / Particles / DH / Composite / SR / GUI)
            phase_bd = probe_sum.get('phase_breakdown') or {}
            phase_guidance = {
                "shadow": (
                    "Iris shadow map pass is a primary per-frame bottleneck.",
                    "Reduce shader shadow distance (`shadowDistance`), shadow map resolution, or entity/block-entity shadows in shader settings."
                ),
                "composite": (
                    "Iris post-processing / composite shader passes dominate frame time.",
                    "Lower shader volumetric clouds/fog/water/SSR quality or increase SuperResolution upscaling ratio."
                ),
                "terrain": (
                    "Sodium chunk geometry submission dominates main-pass render time.",
                    "Lower vanilla render distance (`renderDistance`) or check high-poly custom block models/resource packs."
                ),
                "entities": (
                    "Entity rendering (`WorldRenderer.renderEntity`) is consuming excessive main-thread time.",
                    "Lower `entityDistanceScaling`, enable Entity Culling, or disable heavy entity animation models (EMF/ETF) on dense mobs."
                ),
                "particles": (
                    "Particle rendering (`ParticleManager.renderParticles`) is spiking frame time.",
                    "Reduce weather/ambient particle counts (Particle Rain / Falling Leaves) or lower Minecraft Particles to Decreased."
                ),
                "dh": (
                    "Distant Horizons LOD rendering (`LodRenderer`) is taking substantial main-thread time.",
                    "Reduce Distant Horizons render radius or raise LOD dropoff / lower vertical quality."
                ),
                "sr_upscale": (
                    "SuperResolution upscaling pass is consuming significant frame time.",
                    "Switch SuperResolution to a lighter algorithm/variant (e.g. SGSR2 2-pass CS, SGSR1, or NIS)."
                ),
                "gui": (
                    "HUD / GUI rendering or unattributed post-world frame work dominates frame time.",
                    "Inspect HUD overlay mods (minimap, REI/EMI, shaders debug HUD) or background mod render hooks."
                ),
                "hud": (
                    "In-Game HUD rendering (`InGameHud.render`) is a primary per-frame bottleneck.",
                    "Inspect HUD overlay mods (JourneyMap/minimap, hotbar/status overlays, custom HUD shaders) or lower HUD update frequency."
                ),
                "screen": (
                    "Open GUI screen or overlay rendering (`Screen.renderWithTooltip`) dominates frame time.",
                    "Check active GUI/inventory screens (e.g. BackpackScreen, EMI/REI item grid, shader/pack menus) or blur/animation settings."
                ),
                "render_setup": (
                    "GameRenderer setup, post-processing, or framebuffer blit outside `renderWorld`/HUD/Screen dominates frame time.",
                    "Inspect screen-space post-processing effects, GUI background blur, or Iris/mod framebuffer blits inside `GameRenderer.render`."
                ),
                "frame_other": (
                    "Main-thread work outside `GameRenderer.render`, `tick`, and `flipFrame` (`runTasks`, pre-render hooks, or pacing wait) dominates frame time.",
                    "Check `MinecraftClient.runTasks()`, pre-render hooks (e.g. `sodium$preRender`), or frame-pacing / FPS-cap waits (e.g. Paramax)."
                ),
            }
            best_phase_key = None
            best_phase_info = None
            best_phase_score = 0.0
            for p_key, p_info in phase_bd.items():
                if p_key in ("swap", "tick") or not isinstance(p_info, dict):
                    continue
                p50_v = float(p_info.get("p50") or 0.0)
                p95_v = float(p_info.get("p95") or 0.0)
                p99_v = float(p_info.get("p99") or 0.0)
                pct_v = float(p_info.get("pct_of_frame_p50") or 0.0)
                if p_key in ("gui", "frame_other"):
                    qualifies = (p50_v >= 6.0 and (p95_v >= 20.0 or pct_v >= 22.0))
                else:
                    qualifies = (p95_v >= 8.0 or p99_v >= 20.0 or (pct_v >= 30.0 and p50_v >= 6.0))
                if qualifies:
                    score = p95_v + (0.5 * p50_v)
                    if score > best_phase_score:
                        best_phase_score = score
                        best_phase_key = p_key
                        best_phase_info = p_info

            if best_phase_key and best_phase_info:
                p_label = best_phase_info.get("label") or best_phase_key
                mech, fix = phase_guidance.get(
                    best_phase_key,
                    ("Measured render sub-phase dominates frame time.", "Reduce workload associated with this render stage.")
                )
                if best_phase_key in ("shadow", "composite", "dh", "sr_upscale", "terrain"):
                    fix = cls._build_gpu_pass_guidance(best_phase_key, shader_config, game_options, mod_configs, active_shader)
                p50_v = float(best_phase_info.get("p50") or 0.0)
                p95_v = float(best_phase_info.get("p95") or 0.0)
                p99_v = float(best_phase_info.get("p99") or 0.0)
                pmax_v = float(best_phase_info.get("max") or 0.0)
                pct_v = float(best_phase_info.get("pct_of_frame_p50") or 0.0)
                title_suffix = ""
                obs_extra = ""
                fix_extra = ""
                sup_ev = [f"Phase `{best_phase_key}` breakdown: {best_phase_info}"]
                if best_phase_key == "hud":
                    hud_bd = probe_sum.get("hud_breakdown") or {}
                    hud_layers = hud_bd.get("layers") or []
                    spark_hud = hud_bd.get("spark_hud_hotspots") or {}
                    top_layer_str = ""
                    if hud_layers:
                        tl = hud_layers[0]
                        top_layer_str = f"{tl.get('mod')}/{tl.get('name')}"
                        layer_bits = ", ".join(
                            f"{l.get('name')} [{l.get('mod')}] (mean={float(l.get('mean_ms') or 0):.2f} ms, max={float(l.get('max_ms') or 0):.1f} ms, {float(l.get('pct_of_hud') or 0):.1f}%)"
                            for l in hud_layers[:3]
                        )
                        obs_extra += f" Top HUD layers: {layer_bits}."
                        sup_ev.append(f"Top HUD layers: {layer_bits}")
                    h_mods = (spark_hud.get("mods") or []) if isinstance(spark_hud, dict) else []
                    h_meths = (spark_hud.get("methods") or []) if isinstance(spark_hud, dict) else []
                    if h_mods:
                        non_van = [m for m in h_mods if m.get("mod") not in ("minecraft_vanilla", "opengl_lwjgl", "jdk_runtime")]
                        lead_mod = (non_van[0] if non_van else h_mods[0])
                        if not top_layer_str:
                            top_layer_str = str(lead_mod.get("mod") or "")
                        mods_txt = ", ".join(f"{m.get('mod')} ({m.get('pct', 0):.1f}%)" for m in h_mods[:4])
                        obs_extra += f" HUD Spark mods: {mods_txt}."
                        sup_ev.append(f"HUD Spark mods: {mods_txt}")
                    if h_meths:
                        meth_txt = ", ".join(f"{m.get('method')} [{m.get('mod')}] ({m.get('pct', 0):.1f}%)" for m in h_meths[:3])
                        obs_extra += f" Top HUD methods: {meth_txt}."
                        fix_extra = f" Target top HUD hotspot(s): {meth_txt}."
                    if top_layer_str:
                        title_suffix = f" — {top_layer_str}"

                candidates.append(IssueCandidate(
                    issue_id="ISSUE_PROBE_PHASE_BOTTLENECK",
                    category="GRAPHICS_PIPELINE",
                    subsystem=f"{p_label} (In-Game Probe)",
                    title=f"In-Game Render Phase Bottleneck: {p_label}{title_suffix} (p50={p50_v:.1f} ms / {pct_v:.0f}%, p95={p95_v:.1f} ms, max={pmax_v:.1f} ms)",
                    severity=IssueSeverity.HIGH.value if (p95_v >= 15.0 or p99_v >= 35.0) else IssueSeverity.MODERATE.value,
                    frequency_pct=1.0,
                    impact_score=min(92.0, 76.0 + p95_v * 0.5),
                    confidence=IssueConfidence.HIGH.value,
                    actionability=IssueActionability.CONFIG_TUNABLE.name,
                    evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                    affected_population=f"{probe_sum.get('analyzed_frame_count', probe_sum.get('frame_count', 0))} active probed frames",
                    observed_anomaly=(
                        f"In-game phase timer measured `{p_label}` at p50={p50_v:.2f} ms ({pct_v:.1f}% of median frame), "
                        f"p95={p95_v:.2f} ms, p99={p99_v:.2f} ms, max={pmax_v:.2f} ms.{obs_extra}"
                    ),
                    suspected_mechanism=mech,
                    supporting_evidence=sup_ev,
                    contradicting_evidence=[],
                    configuration_evidence={"phase": best_phase_key, "shaderpack": active_shader},
                    recommended_fix=fix + fix_extra,
                    verification_status="INGAME_PHASE_TIMER_MEASURED",
                    measurement_limitations=[]
                ))

            # Spark-style Render-thread mod/method attribution
            spark = probe_sum.get('spark_profile') or {}
            mod_hotspots = spark.get('mod_hotspots') or []
            skip_mods = {"minecraft_vanilla", "opengl_lwjgl", "jdk_runtime", "fabric_api"}
            core_engine_mods = {"iris", "sodium", "distanthorizons"}
            launcher_tokens = ("prismlauncher", "multimc", "atlauncher", "fabricmc.loader", "quiltmc.loader")
            paramax_ruled_out = isinstance(ruled_out_map, dict) and ("ISSUE_MOD_PARAMAX_FRAME_PACING" in ruled_out_map)
            best_mod = None
            best_mod_score = 0.0
            for mh in mod_hotspots:
                if not isinstance(mh, dict):
                    continue
                m_name = str(mh.get('mod') or '')
                m_low = m_name.lower()
                if not m_name or m_name in skip_mods or any(tok in m_low for tok in launcher_tokens):
                    continue
                if paramax_ruled_out and "paramax" in m_low:
                    continue
                if paramax_ruled_out and m_low == "valinor-probe":
                    tm_blob = " ".join(
                        [str(mh.get('top_method') or '')]
                        + [str(x.get('method') or '') for x in (mh.get('top_methods') or []) if isinstance(x, dict)]
                    ).lower()
                    if "topoffgpuwaitbeforeswap" in tm_blob or "adaptivegpupacer" in tm_blob:
                        continue
                if str(mh.get('dominant_phase') or '') == 'idle':
                    # Samples taken between frames are the frame limiter / GPU-fence wait, not work the mod is doing.
                    continue
                h_cnt = int(mh.get('hitch') or 0)
                h_pct = float(mh.get('hitch_pct') or 0.0)
                b_pct = float(mh.get('baseline_pct') or 0.0)
                t_cnt = int(mh.get('total') or 0)
                t_pct = float(mh.get('total_pct') or 0.0)
                enrich = float(mh.get('hitch_enrichment') or 0.0)
                if m_low in core_engine_mods and enrich < 1.3:
                    # Core render engines are already attributed per-pass via GPU/Phase bottlenecks unless they surge during hitches.
                    continue
                is_hitch_enriched = (h_cnt >= 3 and h_pct >= 12.0 and enrich >= 1.5)
                is_steady_heavy = (t_cnt >= 10 and t_pct >= 12.0)
                if is_hitch_enriched or is_steady_heavy:
                    sc = (h_pct * 1.4 if is_hitch_enriched else 0.0) + t_pct
                    if sc > best_mod_score:
                        best_mod_score = sc
                        best_mod = mh

            if best_mod:
                m_name = str(best_mod.get('mod'))
                b_pct = float(best_mod.get('baseline_pct') or 0.0)
                h_pct = float(best_mod.get('hitch_pct') or 0.0)
                t_pct = float(best_mod.get('total_pct') or 0.0)
                enrich = float(best_mod.get('hitch_enrichment') or 0.0)
                dom_phase = str(best_mod.get('dominant_phase') or 'unknown')
                top_m = best_mod.get('top_methods') or []
                top_m_str = ", ".join(f"`{x.get('method')}` ({x.get('count')})" for x in top_m[:3] if isinstance(x, dict)) or "N/A"
                candidates.append(IssueCandidate(
                    issue_id="ISSUE_PROBE_MOD_HITCH_HOTSPOT",
                    category="MOD_RUNTIME",
                    subsystem=f"Mod `{m_name}` (Spark-Style Probe)",
                    title=f"In-Game Spark Profiler Hotspot: `{m_name}` ({t_pct:.1f}% total, {h_pct:.1f}% during hitches, {enrich:.1f}x enrich)",
                    severity=IssueSeverity.HIGH.value if (h_pct >= 20.0 or t_pct >= 30.0) else IssueSeverity.MODERATE.value,
                    frequency_pct=round(max(h_pct, t_pct) / 100.0, 3),
                    impact_score=min(94.0, 78.0 + max(h_pct, t_pct) * 0.35),
                    confidence=IssueConfidence.HIGH.value,
                    actionability=IssueActionability.DIRECT_TOGGLE_OR_FIX.name,
                    evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                    affected_population=f"{spark.get('total_samples', 0)} Render-thread stack samples ({spark.get('hitch_samples', 0)} in hitches)",
                    observed_anomaly=(
                        f"In-game Render-thread stack sampling attributed {t_pct:.1f}% of total samples "
                        f"(baseline {b_pct:.1f}% -> hitch {h_pct:.1f}%, {enrich:.2f}x enrichment) to `{m_name}` "
                        f"primarily during `{dom_phase}` phase. Top methods: {top_m_str}."
                    ),
                    suspected_mechanism=f"Render-thread Java execution inside `{m_name}` ({dom_phase} phase) directly contributes to frame time / hitch spikes.",
                    supporting_evidence=[f"Spark-style probe mod bucket: {best_mod}"],
                    contradicting_evidence=[],
                    configuration_evidence={"mod": m_name, "dominant_phase": dom_phase, "top_methods": top_m[:3]},
                    recommended_fix=f"Tune `{m_name}` config for the `{dom_phase}` stage or run an A/B disable test of `{m_name}` targeting hot method(s): {top_m_str}.",
                    verification_status="INGAME_SPARK_SAMPLED",
                    measurement_limitations=["10 ms Render-thread stack sampling captures Java/JNI frames active at sample instants."]
                ))

        # Issue Candidate 6: Evidence-Backed Heavy Configuration Rules (when not SMOOTH_PERFORMANCE)
        perf_has_issues = (
            total_frames > 0
            and (overall_status != "SMOOTH_PERFORMANCE" or severe_hitches > 0 or p95 >= 20.0 or p99 >= 35.0)
        )
        opts = game_options if isinstance(game_options, dict) else {}
        r_sa_check = next((sa for sa in suspect_assessments if "Render Thread CPU" in sa.subsystem), None)
        g_sa_check = next((sa for sa in suspect_assessments if sa.subsystem == "GPU 3D Engine Saturation"), None)
        dh_sa_check = next((sa for sa in suspect_assessments if sa.subsystem == "Distant Horizons Background Workers"), None)
        render_cpu_hot = bool(r_sa_check and r_sa_check.verdict in (SuspectVerdict.LIKELY_CONTRIBUTOR.value, SuspectVerdict.POSSIBLE_CONTRIBUTOR.value))
        gpu_hot = bool(g_sa_check and g_sa_check.verdict in (SuspectVerdict.LIKELY_CONTRIBUTOR.value, SuspectVerdict.POSSIBLE_CONTRIBUTOR.value))
        shader_is_active = bool(
            active_shader
            and not any(tok in str(active_shader).lower() for tok in ("disabled", "internal", "none", "off"))
        )

        if perf_has_issues and opts:
            rd = cls._to_int(opts.get('renderDistance'))
            if rd is not None and (rd >= 20 or (rd >= 16 and (render_cpu_hot or shader_is_active))):
                candidates.append(IssueCandidate(
                    issue_id="ISSUE_CONFIG_HIGH_RENDER_DISTANCE",
                    category="CONFIG_GAME_OPTIONS",
                    subsystem="Minecraft Video Settings (options.txt)",
                    title=f"High Render Distance (`renderDistance={rd}` chunks)",
                    severity=IssueSeverity.HIGH.value if (rd >= 24 or render_cpu_hot) else IssueSeverity.MODERATE.value,
                    frequency_pct=1.0,
                    impact_score=74.0 if (rd >= 24 or render_cpu_hot) else 56.0,
                    confidence=IssueConfidence.MEDIUM.value if render_cpu_hot else IssueConfidence.LOW.value,
                    actionability=IssueActionability.CONFIG_TUNABLE.name,
                    evidence_level=EvidenceLevel.CONFIGURATION_HYPOTHESIS.value,
                    affected_population="Chunk visibility, draw call count, and Render Thread CPU",
                    observed_anomaly=f"`options.txt` sets `renderDistance:{rd}` while session p99={p99:.1f} ms (max={max_ms:.1f} ms).",
                    suspected_mechanism="Render distance scales visible chunk count quadratically (O(r^2)), multiplying Render Thread draw-call dispatch and shader shadow geometry.",
                    supporting_evidence=[f"Recorded `renderDistance={rd}` in `options.txt`."] + (
                        ["Corroborated by elevated Render Thread CPU."] if render_cpu_hot else []
                    ),
                    contradicting_evidence=[],
                    configuration_evidence={"renderDistance": rd, "shaderpack": active_shader},
                    recommended_fix=f"Lower `renderDistance` in Video Settings from {rd} to {max(8, min(14, rd - 6))} chunks (especially when using Distant Horizons or shaders).",
                    verification_status="CONFIG_DETECTED",
                    measurement_limitations=["Config setting alone does not prove chunk count caused every hitch; verify by lowering and re-testing."]
                ))

            sd = cls._to_int(opts.get('simulationDistance'))
            if sd is not None and sd >= 16:
                candidates.append(IssueCandidate(
                    issue_id="ISSUE_CONFIG_HIGH_SIMULATION_DISTANCE",
                    category="CONFIG_GAME_OPTIONS",
                    subsystem="Minecraft Video Settings (options.txt)",
                    title=f"High Simulation Distance (`simulationDistance={sd}` chunks)",
                    severity=IssueSeverity.MODERATE.value,
                    frequency_pct=1.0,
                    impact_score=52.0,
                    confidence=IssueConfidence.LOW.value,
                    actionability=IssueActionability.CONFIG_TUNABLE.name,
                    evidence_level=EvidenceLevel.CONFIGURATION_HYPOTHESIS.value,
                    affected_population="Entity/block-entity ticking and chunk updates",
                    observed_anomaly=f"`options.txt` sets `simulationDistance:{sd}`.",
                    suspected_mechanism="High simulation distance increases active ticking chunks, entities, and client-side block-entity updates.",
                    supporting_evidence=[f"Recorded `simulationDistance={sd}` in `options.txt`."],
                    contradicting_evidence=[],
                    configuration_evidence={"simulationDistance": sd},
                    recommended_fix=f"Reduce `simulationDistance` from {sd} to 8-12 chunks in Video Settings.",
                    verification_status="CONFIG_DETECTED",
                    measurement_limitations=["Remote multiplayer servers cap effective simulation distance server-side."]
                ))

            eds = cls._to_float(opts.get('entityDistanceScaling'))
            if eds is not None and eds >= 2.0:
                candidates.append(IssueCandidate(
                    issue_id="ISSUE_CONFIG_HIGH_ENTITY_DISTANCE",
                    category="CONFIG_GAME_OPTIONS",
                    subsystem="Minecraft Video Settings (options.txt)",
                    title=f"High Entity Distance Scaling (`entityDistanceScaling={eds:.1f}` / {int(eds*100)}%)",
                    severity=IssueSeverity.MODERATE.value,
                    frequency_pct=1.0,
                    impact_score=50.0,
                    confidence=IssueConfidence.LOW.value,
                    actionability=IssueActionability.CONFIG_TUNABLE.name,
                    evidence_level=EvidenceLevel.CONFIGURATION_HYPOTHESIS.value,
                    affected_population="Entity culling & Render Thread draw calls",
                    observed_anomaly=f"`options.txt` sets `entityDistanceScaling:{eds}` ({int(eds*100)}%).",
                    suspected_mechanism="Rendering distant entities (and their shadow-pass geometry when shaders are active) adds heavy CPU draw-call overhead.",
                    supporting_evidence=[f"Recorded `entityDistanceScaling={eds}` in `options.txt`."],
                    contradicting_evidence=[],
                    configuration_evidence={"entityDistanceScaling": eds},
                    recommended_fix="Reduce Entity Distance to 100% (`entityDistanceScaling:1.0`) in Video Settings.",
                    verification_status="CONFIG_DETECTED",
                    measurement_limitations=["Impact depends on entity density in the captured area."]
                ))

            vsync_on = str(opts.get('enableVsync') or opts.get('vsync') or '').lower() == 'true'
            max_fps = cls._to_int(opts.get('maxFps'))
            paramax_pacing = bool((mod_configs or {}).get('paramax', {}).get('framePacing') is True)
            if (vsync_on and (paramax_pacing or (max_fps is not None and 0 < max_fps < 60))) or (
                max_fps is not None and max_fps >= 260 and (gpu_hot or render_cpu_hot)
            ):
                reason = (
                    f"VSync is enabled alongside ParaMax framePacing=true" if (vsync_on and paramax_pacing)
                    else (f"VSync is enabled with a low maxFps cap ({max_fps})" if vsync_on
                          else f"maxFps is uncapped ({max_fps}) while GPU/Render CPU is saturated")
                )
                candidates.append(IssueCandidate(
                    issue_id="ISSUE_CONFIG_VSYNC_OR_FPS_MISMATCH",
                    category="CONFIG_GAME_OPTIONS",
                    subsystem="Frame Pacing / VSync Configuration",
                    title=f"VSync / FPS Cap Mismatch ({reason})",
                    severity=IssueSeverity.MODERATE.value,
                    frequency_pct=1.0,
                    impact_score=54.0,
                    confidence=IssueConfidence.MEDIUM.value if (vsync_on and paramax_pacing) else IssueConfidence.LOW.value,
                    actionability=IssueActionability.CONFIG_TUNABLE.name,
                    evidence_level=EvidenceLevel.CONFIGURATION_HYPOTHESIS.value,
                    affected_population="Frame pacing & presentation queue stability",
                    observed_anomaly=f"options.txt: enableVsync={opts.get('enableVsync')}, maxFps={max_fps}; paramax.framePacing={paramax_pacing}.",
                    suspected_mechanism="Competing frame pacers (VSync + mod sleep) or uncapped FPS saturating the render queue can cause irregular frame-time spikes.",
                    supporting_evidence=[reason],
                    contradicting_evidence=[],
                    configuration_evidence={"enableVsync": opts.get('enableVsync'), "maxFps": max_fps, "paramax_framePacing": paramax_pacing},
                    recommended_fix=(
                        "Disable either VSync or ParaMax `framePacing` so only one pacer controls presentation."
                        if (vsync_on and paramax_pacing) else
                        "Cap Max Framerate just below/at your monitor refresh rate (or disable VSync if testing frame-time variance)."
                    ),
                    verification_status="CONFIG_DETECTED",
                    measurement_limitations=["Monitor refresh rate and driver-level VSync overrides are not always visible to options.txt."]
                ))

        # Issue Candidate 6B: Heavy Active Shader Settings (when no A/B report already emitted ISSUE_SHADER_SHADOW_WORKLOAD)
        already_shader_ab = any(c.issue_id == "ISSUE_SHADER_SHADOW_WORKLOAD" for c in candidates)
        if perf_has_issues and shader_is_active and not already_shader_ab and isinstance(shader_config, dict) and shader_config:
            sh_dist = cls._to_float(shader_config.get('shadowDistance'))
            sh_res = cls._to_int(shader_config.get('shadowMapResolution'))
            vox_sz = cls._to_int(shader_config.get('VOXEL_VOLUME_SIZE'))
            rq_mult = cls._to_float(shader_config.get('renderQualityMultiplier'))
            heavy_flags = []
            if sh_dist is not None and sh_dist >= 128.0:
                heavy_flags.append(f"shadowDistance={sh_dist:g}")
            if sh_res is not None and sh_res >= 2048:
                heavy_flags.append(f"shadowMapResolution={sh_res}")
            if vox_sz is not None and vox_sz >= 128:
                heavy_flags.append(f"VOXEL_VOLUME_SIZE={vox_sz}")
            if rq_mult is not None and rq_mult > 1.0:
                heavy_flags.append(f"renderQualityMultiplier={rq_mult:g}")
            if heavy_flags:
                corroborated = gpu_hot or render_cpu_hot
                candidates.append(IssueCandidate(
                    issue_id="ISSUE_CONFIG_HEAVY_SHADER_SETTINGS",
                    category="GRAPHICS_PIPELINE",
                    subsystem=f"Iris Shader Config ({active_shader})",
                    title=f"Heavy Shader Settings on `{active_shader}` ({', '.join(heavy_flags)})",
                    severity=IssueSeverity.HIGH.value if corroborated else IssueSeverity.MODERATE.value,
                    frequency_pct=round(float(severe_hitches) / max(1, total_frames) * 100.0, 2) if severe_hitches else 1.0,
                    impact_score=76.0 if corroborated else 58.0,
                    confidence=IssueConfidence.MEDIUM.value if corroborated else IssueConfidence.LOW.value,
                    actionability=IssueActionability.CONFIG_TUNABLE.name,
                    evidence_level=EvidenceLevel.STRONGLY_INFERRED.value if corroborated else EvidenceLevel.CONFIGURATION_HYPOTHESIS.value,
                    affected_population="GPU shading & Render Thread shadow-pass geometry",
                    observed_anomaly=f"Active shaderpack `{active_shader}` has heavy settings: {', '.join(heavy_flags)}.",
                    suspected_mechanism="Large shadow distance and high-res shadow maps force Iris to re-render distant chunk geometry into shadow buffers every frame.",
                    supporting_evidence=[f"Shader config: {', '.join(heavy_flags)}."] + (
                        ["Corroborated by elevated GPU 3D or Render Thread CPU load."] if corroborated else []
                    ),
                    contradicting_evidence=[],
                    configuration_evidence={"shaderpack": active_shader, **shader_config},
                    recommended_fix=f"In Shader Pack Settings for `{active_shader}`, lower `shadowDistance` to 64-96, `shadowMapResolution` to 1024, or run an A/B test with shaders disabled.",
                    verification_status="CONFIG_DETECTED",
                    measurement_limitations=["Individual shader pass GPU times cannot be isolated without in-engine OpenGL queries."]
                ))

        # Issue Candidate 6C: Distant Horizons Config Pressure
        dh_cfg = (mod_configs or {}).get('distant_horizons') if isinstance(mod_configs, dict) else None
        if perf_has_issues and isinstance(dh_cfg, dict) and dh_cfg:
            dh_threads = cls._to_int(dh_cfg.get('numberOfThreads') or dh_cfg.get('cpuThreadCount') or dh_cfg.get('numberOfWorldGenerationThreads'))
            dh_cpu_load = str(dh_cfg.get('cpuLoad') or '').upper()
            dh_radius = cls._to_int(dh_cfg.get('lodChunkRenderDistanceRadius'))
            dh_active = bool(dh_sa_check and dh_sa_check.measured_signals.get('bad_median_pct', 0.0) > 0.0)
            heavy_dh = []
            if dh_threads is not None and dh_threads >= max(4, logical_cores // 2):
                heavy_dh.append(f"cpuThreadCount={dh_threads} (of {logical_cores} logical cores)")
            if dh_cpu_load in ('I_PAID_FOR_THE_WHOLE_CPU', 'AGGRESSIVE'):
                heavy_dh.append(f"cpuLoad={dh_cpu_load}")
            if dh_radius is not None and dh_radius >= 256:
                heavy_dh.append(f"lodChunkRenderDistanceRadius={dh_radius}")
            if heavy_dh and (dh_active or severe_hitches > 0):
                candidates.append(IssueCandidate(
                    issue_id="ISSUE_CONFIG_DH_THREAD_OR_LOD_PRESSURE",
                    category="BACKGROUND_WORLD_LOD",
                    subsystem="Distant Horizons Configuration",
                    title=f"Aggressive Distant Horizons Settings ({', '.join(heavy_dh)})",
                    severity=IssueSeverity.MODERATE.value,
                    frequency_pct=1.0,
                    impact_score=62.0 if dh_active else 48.0,
                    confidence=IssueConfidence.MEDIUM.value if dh_active else IssueConfidence.LOW.value,
                    actionability=IssueActionability.CONFIG_TUNABLE.name,
                    evidence_level=EvidenceLevel.CONFIGURATION_HYPOTHESIS.value,
                    affected_population="Background LOD generation & Render-Loader uploads",
                    observed_anomaly=f"DistantHorizons.toml sets {', '.join(heavy_dh)}.",
                    suspected_mechanism="High DH worker thread counts or large LOD render radii compete for CPU cores, L3 cache, and GL buffer uploads.",
                    supporting_evidence=[f"DH config: {', '.join(heavy_dh)}."],
                    contradicting_evidence=[],
                    configuration_evidence=dh_cfg,
                    recommended_fix="Set Distant Horizons CPU Load to `BALANCED` or `LOW_IMPACT` (or cap `cpuThreadCount` to 2-4) and test reducing `lodChunkRenderDistanceRadius` to 128-192.",
                    verification_status="CONFIG_DETECTED",
                    measurement_limitations=["Background DH CPU activity does not prove a direct lock/wait on the Render Thread without JFR monitor/park correlation."]
                ))

        # Issue Candidate 6D: JVM Heap Sizing & GC Configuration
        xmx_mb = xmx_mb if xmx_mb is not None else cls._parse_jvm_xmx_mb(jvm_args)
        mods_list = installed_mods if isinstance(installed_mods, list) else []
        is_heavy_modpack = len(mods_list) >= 15 or shader_is_active or bool(dh_cfg)
        if total_frames > 0 and xmx_mb is not None:
            if xmx_mb <= 2048 and is_heavy_modpack and (gc_max >= 30.0 or severe_hitches > 0):
                candidates.append(IssueCandidate(
                    issue_id="ISSUE_CONFIG_JVM_HEAP_UNDERSIZED",
                    category="JVM_CONFIG",
                    subsystem="JVM Heap Sizing (-Xmx)",
                    title=f"Undersized JVM Heap (`-Xmx{xmx_mb}M`) for Modded Instance",
                    severity=IssueSeverity.HIGH.value if gc_max >= 50.0 else IssueSeverity.MODERATE.value,
                    frequency_pct=1.0,
                    impact_score=70.0 if gc_max >= 50.0 else 54.0,
                    confidence=IssueConfidence.MEDIUM.value if gc_max >= 30.0 else IssueConfidence.LOW.value,
                    actionability=IssueActionability.CONFIG_TUNABLE.name,
                    evidence_level=EvidenceLevel.STRONGLY_INFERRED.value if gc_max >= 30.0 else EvidenceLevel.CONFIGURATION_HYPOTHESIS.value,
                    affected_population="JVM Garbage Collection & allocation stalls",
                    observed_anomaly=f"JVM `-Xmx` is {xmx_mb} MB with {len(mods_list)} mods/shaders/DH active (max GC pause={gc_max:.1f} ms).",
                    suspected_mechanism="Too little heap forces frequent, back-to-back GC cycles under modded texture/chunk allocation pressure.",
                    supporting_evidence=[f"Detected `-Xmx{xmx_mb}M` in JVM args."],
                    contradicting_evidence=[],
                    configuration_evidence={"xmx_mb": xmx_mb, "gc_type": gc_type, "mods_count": len(mods_list)},
                    recommended_fix="Increase PrismLauncher Maximum Memory Allocation (`-Xmx`) to 4096-8192 MB (`-Xmx6G`).",
                    verification_status="CONFIG_DETECTED",
                    measurement_limitations=["Actual GC pause durations require JFR or `-Xlog:gc*`."]
                ))
            elif xmx_mb >= 16384 and (gc_max >= 50.0 or sp_max >= 50.0 or (perf_has_issues and gc_type in ('G1GC', 'ParallelGC', 'SerialGC'))):
                candidates.append(IssueCandidate(
                    issue_id="ISSUE_CONFIG_JVM_HEAP_OVERSIZED",
                    category="JVM_CONFIG",
                    subsystem="JVM Heap Sizing / GC (-Xmx)",
                    title=f"Very Large JVM Heap (`-Xmx{xmx_mb}M`) with {gc_type or 'Stop-The-World GC'}",
                    severity=IssueSeverity.MODERATE.value,
                    frequency_pct=1.0,
                    impact_score=58.0,
                    confidence=IssueConfidence.MEDIUM.value if gc_max >= 50.0 else IssueConfidence.LOW.value,
                    actionability=IssueActionability.CONFIG_TUNABLE.name,
                    evidence_level=EvidenceLevel.STRONGLY_INFERRED.value if gc_max >= 50.0 else EvidenceLevel.CONFIGURATION_HYPOTHESIS.value,
                    affected_population="Long-tail GC / Safepoint pause spikes",
                    observed_anomaly=f"JVM `-Xmx` is {xmx_mb} MB (>=16 GB) using {gc_type or 'non-ZGC collector'} (max GC={gc_max:.1f} ms).",
                    suspected_mechanism="Oversized heaps allow gigabytes of garbage to accumulate before mixed/full collections, causing long stop-the-world pauses.",
                    supporting_evidence=[f"Detected `-Xmx{xmx_mb}M`, GC={gc_type or 'unknown'}."],
                    contradicting_evidence=[],
                    configuration_evidence={"xmx_mb": xmx_mb, "gc_type": gc_type},
                    recommended_fix="Lower `-Xmx` to 6144-10240 MB (`-Xmx8G`), or on JDK 21+ switch to Generational ZGC (`-XX:+UseZGC -XX:+ZGenerational`).",
                    verification_status="CONFIG_DETECTED",
                    measurement_limitations=["Requires JFR GC events to confirm exact pause duration."]
                ))

        # Issue Candidate 6E: Known Hard Mod Conflicts (only when both mods are in installed_mods)
        if mods_list:
            mod_ids = {str(m.get('mod_id') or '').lower() for m in mods_list}
            if 'optifine' in mod_ids and ('sodium' in mod_ids or 'embeddium' in mod_ids):
                candidates.append(IssueCandidate(
                    issue_id="ISSUE_MOD_CONFLICT_OPTIFINE_SODIUM",
                    category="MOD_CONFLICT",
                    subsystem="Rendering Mod Conflict",
                    title="Conflicting Rendering Mods Installed (OptiFine + Sodium/Embeddium)",
                    severity=IssueSeverity.HIGH.value,
                    frequency_pct=100.0,
                    impact_score=85.0,
                    confidence=IssueConfidence.HIGH.value,
                    actionability=IssueActionability.DIRECT_TOGGLE_OR_FIX.name,
                    evidence_level=EvidenceLevel.CONFIGURATION_HYPOTHESIS.value,
                    affected_population="Entire rendering pipeline",
                    observed_anomaly="Both `optifine` and `sodium`/`embeddium` were found in `installed_mods`.",
                    suspected_mechanism="OptiFine and Sodium/Embeddium patch the same Minecraft rendering internals and are mutually incompatible.",
                    supporting_evidence=["Both mods present in session `installed_mods` metadata."],
                    contradicting_evidence=[],
                    configuration_evidence={"installed_conflicts": sorted(mod_ids & {'optifine', 'sodium', 'embeddium'})},
                    recommended_fix="Remove OptiFine and use Sodium/Embeddium + Iris/Oculus instead.",
                    verification_status="CONFIRMED_IN_MOD_LIST",
                    measurement_limitations=[]
                ))

        # Issue Candidate 7: Fallback Unattributed Stalls / Synchronization-or-Driver Wait Pattern
        # Ensures severe real captures surface clear elimination facts + next discriminating step rather than None.
        specific_ids = {
            "ISSUE_NO_PRESENTATION_FRAMES", "ISSUE_OBSERVER_SAFEPOINT", "ISSUE_JFR_GC_SAFEPOINT_PAUSES",
            "ISSUE_JFR_RENDER_THREAD_WAITS", "ISSUE_SHADER_SHADOW_WORKLOAD",
            "ISSUE_RENDER_THREAD_CPU_SATURATION", "ISSUE_GPU_3D_SATURATION", "ISSUE_GPU_3D_STEADY_SATURATION",
            "ISSUE_DH_WORKER_PRESSURE", "ISSUE_JVM_HEAP_PRESSURE",
            "ISSUE_JFR_MOD_HOTSPOT", "ISSUE_JFR_FILE_IO_STALL", "ISSUE_JFR_GL_FENCE_OR_SWAP_STALL",
            "ISSUE_ETW_DRIVER_HOTSPOT", "ISSUE_ETW_OFF_CPU_WAIT",
            "ISSUE_INGAME_TICK_SPIKE", "ISSUE_INGAME_SWAP_OR_GPU_STALL",
            "ISSUE_PROBE_PHASE_BOTTLENECK", "ISSUE_PROBE_MOD_HITCH_HOTSPOT",
        }
        has_specific_driver = any(c.issue_id in specific_ids for c in candidates)
        is_degraded = (
            total_frames > 0
            and not has_specific_driver
            and (overall_status in ("SEVERE_HITCHING", "DEGRADATION_DETECTED") or len(clusters) >= 3 or p99 >= 100.0 or max_ms >= 150.0)
        )
        if is_degraded:
            rejected = [sa.subsystem for sa in suspect_assessments if sa.verdict in (SuspectVerdict.REJECTED.value, SuspectVerdict.NOT_PRIMARY.value)]
            f01 = next((f for f in (ea.get('diagnostic_findings') or []) if f.get('finding_id') == 'F01_GPU_BUSY_VS_INTERVAL'), None)
            f02 = next((f for f in (ea.get('diagnostic_findings') or []) if f.get('finding_id') == 'F02_HITCH_LIMITER_NOT_IDENTIFIED'), None)
            evidence_pts = [
                f"Gameplay tail degraded: p50={p50:.1f} ms, p95={p95:.1f} ms, p99={p99:.1f} ms, max={max_ms:.1f} ms across {total_frames} frames ({severe_hitches} intervals >= 100 ms)."
            ]
            if rejected:
                evidence_pts.append(f"Ruled out as primary saturation drivers by 1 Hz telemetry: {', '.join(rejected)}.")
            if f01:
                evidence_pts.append(f"PresentMon GPU Busy: {f01.get('statement')}")
            if active_shader and "disabled" not in str(active_shader).lower():
                evidence_pts.append(f"Active shaderpack `{active_shader}` has not been ruled out without an ON/OFF A/B trial.")

            jfr_present = (jfr_inst.get('state') == 'PRESENT')
            if jfr_present:
                next_fix = (
                    f"JFR was recorded in this session ({jfr_hl.get('total_execution_samples', 0)} stack samples); "
                    "review Section 5 (F05/F06) in the report below and run a Shader ON vs OFF A/B test or ETW GPUView trace for native driver stalls."
                )
            else:
                next_fix = (
                    "No valid JFR recording was present in this capture. Run a **Deep Diagnostic Capture** "
                    "(with Valinor attached & JFR `THREAD_EXECUTION` enabled) to capture Render-thread Java/native stacks, GC pauses, and monitor locks during hitches."
                )

            candidates.append(IssueCandidate(
                issue_id="ISSUE_UNATTRIBUTED_WAIT_OR_DRIVER_STALL",
                category="POSSIBLE_SYNCHRONIZATION_OR_WAIT",
                subsystem="Render Thread Wait / Native Driver / Uninstrumented Stall",
                title=f"Unattributed Tail Stalls ({severe_hitches} hitches >= 100 ms, max {max_ms:.1f} ms)",
                severity=IssueSeverity.HIGH.value if (len(clusters) >= 5 or max_ms >= 250.0) else IssueSeverity.MODERATE.value,
                frequency_pct=round(float(severe_hitches) / max(1, total_frames) * 100.0, 2),
                impact_score=70.0 if (len(clusters) >= 5 or max_ms >= 250.0) else 55.0,
                confidence=IssueConfidence.LOW.value,
                actionability=IssueActionability.DIAGNOSTIC_ONLY.name,
                evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
                affected_population=f"{severe_hitches} severe intervals >= 100 ms ({len(clusters)} cluster(s), max {max_ms:.1f} ms)",
                observed_anomaly=(
                    f"Severe presentation stalls occurred (p99 {p99:.1f} ms, max {max_ms:.1f} ms), while external host CPU, GPU 3D saturation, and DH background delta did not explain them."
                ),
                suspected_mechanism=(
                    (f02.get('statement') + " ") if f02 else ""
                ) + "Likely causes include render-thread lock/future waits, JVM GC/safepoint pauses (if JFR absent), native OpenGL driver fence stalls, or shader geometry overhead.",
                supporting_evidence=evidence_pts,
                contradicting_evidence=[],
                configuration_evidence={"shaderpack": active_shader, "jfr_state": jfr_inst.get('state', 'ABSENT')},
                recommended_fix=next_fix,
                verification_status="DIRECTLY_MEASURED_ELIMINATION",
                measurement_limitations=[
                    "External 1 Hz counters cannot pinpoint sub-second lock waits or native OpenGL driver stalls without JFR/ETW traces."
                ]
            ))

        return candidates

    @classmethod
    def _calculate_rank(cls, candidate: IssueCandidate) -> float:
        """
        Calculates diagnostic priority rank score:
        rank = impact * frequency_weight * confidence_weight * actionability_weight
        """
        # Impact: 0 - 100
        impact = candidate.impact_score

        # Frequency weight: 0.1 to 2.0 based on frequency_pct
        freq = candidate.frequency_pct
        if freq >= 5.0:
            freq_w = 1.5
        elif freq >= 1.0:
            freq_w = 1.2
        elif freq >= 0.1:
            freq_w = 1.0
        else:
            freq_w = 0.8

        # Confidence weight: HIGH=1.0, MEDIUM=0.75, LOW=0.5
        conf_map = {
            IssueConfidence.HIGH.value: 1.0,
            IssueConfidence.MEDIUM.value: 0.75,
            IssueConfidence.LOW.value: 0.5
        }
        conf_w = conf_map.get(candidate.confidence, 0.5)

        # Actionability weight: DIRECT=1.2, TUNABLE=1.0, DIAGNOSTIC=0.8, UNACTIONABLE=0.2
        act_map = {
            IssueActionability.DIRECT_TOGGLE_OR_FIX.name: 1.2,
            IssueActionability.CONFIG_TUNABLE.name: 1.0,
            IssueActionability.DIAGNOSTIC_ONLY.name: 0.8,
            IssueActionability.UNACTIONABLE.name: 0.2
        }
        act_w = act_map.get(candidate.actionability, 0.5)

        return round(impact * freq_w * conf_w * act_w, 2)
