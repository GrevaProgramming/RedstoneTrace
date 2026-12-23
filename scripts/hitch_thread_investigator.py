"""
Valinor Diagnostics - Phase 14: Hitch-Window Thread-State and Wait Investigation

Provides deep diagnostic parsing of HotSpot JVM Thread.print snapshots,
focused specifically on the Minecraft Render Thread and cooperating worker threads.

Key Capabilities:
1. ThreadStateSnapshotParser:
   - Full parser for HotSpot JVM Thread.print outputs (JDK 21 compatible).
   - Extracts thread name, Java state, OS TID (nid), lock/monitor contention,
     waiting-on/parked-on object references, ownable synchronizers, and stack frames.
   - Explicitly resolves Lock Owner relationships (e.g. Render Thread blocked on monitor owned by Thread X).
   - Classifies wait mechanisms (LockSupport.park, Object.wait, ConditionObject.await, Native/Driver graphics call).
   - Classifies Render Thread diagnostic category:
     RENDER_RUNNABLE, RENDER_BLOCKED, RENDER_WAITING, RENDER_TIMED_WAITING,
     RENDER_PARKED, RENDER_MONITOR_CONTENTION, RENDER_DRIVER_OR_NATIVE_WAIT, RENDER_UNKNOWN.

2. DiagnosticExecutionBudget:
   - Enforces strict execution budget and rate limits on diagnostic jcmd execution.
   - Records command latency, duration, return code, and stdout/stderr sizes.
   - Prevents continuous or per-frame execution.

3. HitchWindowThreadInvestigator:
   - Correlates thread-state snapshots with PresentMon presentation hitch clusters.
   - Retrospective analyzer that evaluates whether an existing session has thread dump data
     and reports limitations honestly without fabricating historical snapshots.
"""

import os
import re
import json
from enum import Enum
from dataclasses import dataclass, field, asdict
from typing import Dict, List, Optional, Any, Tuple


class RenderThreadCategory(Enum):
    RENDER_RUNNABLE = "RENDER_RUNNABLE"
    RENDER_BLOCKED = "RENDER_BLOCKED"
    RENDER_WAITING = "RENDER_WAITING"
    RENDER_TIMED_WAITING = "RENDER_TIMED_WAITING"
    RENDER_PARKED = "RENDER_PARKED"
    RENDER_MONITOR_CONTENTION = "RENDER_MONITOR_CONTENTION"
    RENDER_DRIVER_OR_NATIVE_WAIT = "RENDER_DRIVER_OR_NATIVE_WAIT"
    RENDER_UNKNOWN = "RENDER_UNKNOWN"


class WaitMechanism(Enum):
    NONE = "NONE"
    LOCKSUPPORT_PARK = "LOCKSUPPORT_PARK"
    OBJECT_WAIT = "OBJECT_WAIT"
    CONDITION_AWAIT = "CONDITION_AWAIT"
    MONITOR_ENTER = "MONITOR_ENTER"
    NATIVE_OR_GRAPHICS_DISPATCH = "NATIVE_OR_GRAPHICS_DISPATCH"
    UNKNOWN = "UNKNOWN"


@dataclass
class ParsedThreadState:
    thread_name: str
    java_thread_id: Optional[int]
    os_tid: Optional[int]
    java_state: str                    # RUNNABLE, BLOCKED, WAITING, TIMED_WAITING, etc.
    raw_header_state: Optional[str]
    is_daemon: bool
    priority: Optional[int]
    stack_frames: List[str]
    waiting_on_object: Optional[str] = None
    waiting_on_class: Optional[str] = None
    lock_owner_tid: Optional[int] = None
    lock_owner_name: Optional[str] = None
    locked_monitors: List[str] = field(default_factory=list)
    locked_synchronizers: List[str] = field(default_factory=list)
    wait_mechanism: str = WaitMechanism.NONE.value

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ThreadDumpSnapshot:
    snapshot_id: str
    timestamp_mono: float
    command_latency_ms: float
    target_pid: int
    thread_count: int
    render_thread: Optional[ParsedThreadState]
    other_priority_threads: Dict[str, ParsedThreadState]
    raw_thread_states: Dict[str, ParsedThreadState] = field(default_factory=dict)
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        if self.render_thread:
            d['render_thread'] = self.render_thread.to_dict()
        d['other_priority_threads'] = {k: v.to_dict() for k, v in self.other_priority_threads.items()}
        d.pop('raw_thread_states', None)  # keep summary lean
        return d


class ThreadStateSnapshotParser:
    """
    Parses HotSpot JVM Thread.print snapshots into structured data models.
    Supports JDK 21+ format and resolves cross-thread lock monitor ownership.
    """
    HEADER_REGEX = re.compile(
        r'^"(?P<name>.*)"\s+(?:#(?P<jid>\d+)\s+)?(?:\[(?P<tid>\d+)\]\s+)?(?P<daemon>daemon\s+)?prio=(?P<prio>\d+)\s+os_prio=(?P<os_prio>\d+)\s+(?:cpu=(?P<cpu>[\d\.]+)ms\s+)?(?:elapsed=(?P<elapsed>[\d\.]+)s\s+)?tid=(?P<tid_hex>0x[0-9a-fA-F]+)\s+nid=(?P<nid>0x[0-9a-fA-F]+|\d+)\s*(?P<extra>.*)$'
    )
    STATE_REGEX = re.compile(r'java\.lang\.Thread\.State:\s+([A-Z_]+)(?:\s+\((.*?)\))?')
    WAIT_OBJECT_REGEX = re.compile(r'-\s+(?:waiting on|waiting to lock|parking to wait for)\s+<(?P<addr>0x[0-9a-fA-F]+)>\s*(?:\(a\s+(?P<cls>.*?)\))?')
    LOCKED_OBJECT_REGEX = re.compile(r'-\s+locked\s+<(?P<addr>0x[0-9a-fA-F]+)>\s*(?:\(a\s+(?P<cls>.*?)\))?')

    @classmethod
    def parse_full_dump(cls, dump_text: str, timestamp_mono: float = 0.0, latency_ms: float = 0.0, target_pid: int = 0) -> ThreadDumpSnapshot:
        if not dump_text:
            return ThreadDumpSnapshot(
                snapshot_id="empty",
                timestamp_mono=timestamp_mono,
                command_latency_ms=latency_ms,
                target_pid=target_pid,
                thread_count=0,
                render_thread=None,
                other_priority_threads={}
            )

        lines = dump_text.splitlines()
        thread_blocks: List[List[str]] = []
        current_block: List[str] = []

        for line in lines:
            if line.startswith('"') and 'nid=' in line:
                if current_block:
                    thread_blocks.append(current_block)
                current_block = [line]
            elif current_block:
                current_block.append(line)

        if current_block:
            thread_blocks.append(current_block)

        parsed_threads: Dict[str, ParsedThreadState] = {}
        # Also track who owns which lock address: lock_addr -> thread_name
        lock_owners: Dict[str, Tuple[str, Optional[int]]] = {}

        for block in thread_blocks:
            t_obj = cls._parse_single_thread(block)
            if t_obj:
                parsed_threads[t_obj.thread_name] = t_obj
                for l_addr in t_obj.locked_monitors:
                    lock_owners[l_addr] = (t_obj.thread_name, t_obj.os_tid)

        # Cross-reference lock ownership
        for t_obj in parsed_threads.values():
            if t_obj.waiting_on_object and t_obj.waiting_on_object in lock_owners:
                owner_name, owner_tid = lock_owners[t_obj.waiting_on_object]
                t_obj.lock_owner_name = owner_name
                t_obj.lock_owner_tid = owner_tid

        # Priority threads extraction (prefer modern 'Render thread', fall back to legacy 'Client thread')
        render_th = parsed_threads.get("Render thread") or parsed_threads.get("Client thread")
        render_name = render_th.thread_name if render_th is not None else "Render thread"
        other_pri: Dict[str, ParsedThreadState] = {}
        for name, t in parsed_threads.items():
            if name != render_name:
                if any(dh in name.lower() for dh in ["distant horizons", "render loader", "lod builder", "dh"]):
                    other_pri[name] = t
                elif name.startswith("Server thread") or name.startswith("Client thread") or "worker" in name.lower():
                    if t.java_state in ["BLOCKED", "RUNNABLE"] or t.waiting_on_object is not None:
                        other_pri[name] = t

        return ThreadDumpSnapshot(
            snapshot_id=f"snap_{int(timestamp_mono*1000)}",
            timestamp_mono=timestamp_mono,
            command_latency_ms=latency_ms,
            target_pid=target_pid,
            thread_count=len(parsed_threads),
            render_thread=render_th,
            other_priority_threads=other_pri,
            raw_thread_states=parsed_threads
        )

    @classmethod
    def _parse_single_thread(cls, block: List[str]) -> Optional[ParsedThreadState]:
        if not block:
            return None
        header = block[0].strip()
        m_hdr = cls.HEADER_REGEX.match(header)
        if not m_hdr:
            # Fallback simple header parsing
            end_q = header.find('"', 1)
            if end_q == -1:
                return None
            name = header[1:end_q]
            nid_idx = header.find('nid=')
            os_tid = None
            if nid_idx != -1:
                part = header[nid_idx+4:].split()[0].rstrip(';,')
                try:
                    os_tid = int(part, 16) if part.lower().startswith('0x') else int(part, 10)
                except ValueError:
                    pass
            jid = None
            is_daemon = 'daemon' in header
            prio = None
            extra = header[end_q+1:].strip()
        else:
            name = m_hdr.group('name')
            jid = int(m_hdr.group('jid')) if m_hdr.group('jid') else None
            nid_raw = m_hdr.group('nid')
            try:
                os_tid = int(nid_raw, 16) if nid_raw.startswith('0x') or nid_raw.startswith('0X') else int(nid_raw, 10)
            except ValueError:
                os_tid = None
            is_daemon = bool(m_hdr.group('daemon'))
            prio = int(m_hdr.group('prio')) if m_hdr.group('prio') else None
            extra = m_hdr.group('extra')

        state_str = "UNKNOWN"
        raw_header_state = extra
        stack_frames: List[str] = []
        waiting_on = None
        waiting_cls = None
        locked_monitors: List[str] = []
        locked_syncs: List[str] = []

        in_sync_section = False

        for line in block[1:]:
            line_str = line.strip()
            if not line_str:
                continue

            if line_str.startswith("java.lang.Thread.State:"):
                m_st = cls.STATE_REGEX.search(line_str)
                if m_st:
                    state_str = m_st.group(1)
                continue

            if "Locked ownable synchronizers:" in line_str:
                in_sync_section = True
                continue

            if in_sync_section:
                if line_str.startswith("- <"):
                    m_s = re.search(r'<(?P<addr>0x[0-9a-fA-F]+)>\s*(?:\(a\s+(?P<cls>.*?)\))?', line_str)
                    if m_s:
                        locked_syncs.append(m_s.group('addr'))
                continue

            if line_str.startswith("at "):
                stack_frames.append(line_str[3:])
                continue

            m_w = cls.WAIT_OBJECT_REGEX.search(line_str)
            if m_w:
                waiting_on = m_w.group('addr')
                waiting_cls = m_w.group('cls')
                continue

            m_l = cls.LOCKED_OBJECT_REGEX.search(line_str)
            if m_l:
                locked_monitors.append(m_l.group('addr'))
                continue

        # Classify wait mechanism
        wait_mech = WaitMechanism.NONE.value
        top_frames = " ".join(stack_frames[:5]).lower() if stack_frames else ""
        if "locksupport.park" in top_frames or "unsafe.park" in top_frames:
            wait_mech = WaitMechanism.LOCKSUPPORT_PARK.value
        elif "object.wait" in top_frames:
            wait_mech = WaitMechanism.OBJECT_WAIT.value
        elif "conditionobject.await" in top_frames or "condition.await" in top_frames:
            wait_mech = WaitMechanism.CONDITION_AWAIT.value
        elif state_str == "BLOCKED" or "waiting to lock" in "\n".join(block):
            wait_mech = WaitMechanism.MONITOR_ENTER.value
        elif any(g in top_frames for g in ["lwjgl", "glfw", "opengl", "gl_"]):
            wait_mech = WaitMechanism.NATIVE_OR_GRAPHICS_DISPATCH.value

        return ParsedThreadState(
            thread_name=name,
            java_thread_id=jid,
            os_tid=os_tid,
            java_state=state_str,
            raw_header_state=raw_header_state,
            is_daemon=is_daemon,
            priority=prio,
            stack_frames=stack_frames,
            waiting_on_object=waiting_on,
            waiting_on_class=waiting_cls,
            locked_monitors=locked_monitors,
            locked_synchronizers=locked_syncs,
            wait_mechanism=wait_mech
        )

    @classmethod
    def classify_render_thread(cls, render_th: Optional[ParsedThreadState]) -> RenderThreadCategory:
        """
        Classifies the Render Thread state category objectively based on observed state and stack.
        """
        if not render_th:
            return RenderThreadCategory.RENDER_UNKNOWN

        st = render_th.java_state.upper()
        wm = render_th.wait_mechanism

        if st == "RUNNABLE":
            top_stack = " ".join(render_th.stack_frames[:3]).lower()
            if any(g in top_stack for g in ["org.lwjgl.opengl", "org.lwjgl.glfw", "gl11", "gl30", "swapbuffers", "pollevents"]):
                return RenderThreadCategory.RENDER_DRIVER_OR_NATIVE_WAIT
            return RenderThreadCategory.RENDER_RUNNABLE

        elif st == "BLOCKED":
            if render_th.lock_owner_name is not None:
                return RenderThreadCategory.RENDER_MONITOR_CONTENTION
            return RenderThreadCategory.RENDER_BLOCKED

        elif st == "WAITING":
            if wm == WaitMechanism.LOCKSUPPORT_PARK.value:
                return RenderThreadCategory.RENDER_PARKED
            return RenderThreadCategory.RENDER_WAITING

        elif st == "TIMED_WAITING":
            if wm == WaitMechanism.LOCKSUPPORT_PARK.value:
                return RenderThreadCategory.RENDER_PARKED
            return RenderThreadCategory.RENDER_TIMED_WAITING

        return RenderThreadCategory.RENDER_UNKNOWN


class DiagnosticExecutionBudget:
    """
    Enforces a strict execution budget to prevent diagnostic overhead from impacting gameplay.
    - Limits maximum total snapshots per session.
    - Limits minimum spacing (cooldown) between snapshot collections.
    - Records diagnostic command latency and return code.
    """
    def __init__(self, max_total_snapshots: int = 15, cooldown_s: float = 3.0):
        self.max_total_snapshots = max_total_snapshots
        self.cooldown_s = cooldown_s
        self.snapshots_executed = 0
        self.last_execution_mono = 0.0
        self.history: List[Dict[str, Any]] = []

    def can_execute(self, now_mono: float) -> bool:
        if self.snapshots_executed >= self.max_total_snapshots:
            return False
        if (now_mono - self.last_execution_mono) < self.cooldown_s:
            return False
        return True

    def record_execution(self, start_mono: float, end_mono: float, returncode: int, stdout_len: int, stderr_len: int):
        self.snapshots_executed += 1
        self.last_execution_mono = end_mono
        dur_ms = round((end_mono - start_mono) * 1000.0, 1)
        self.history.append({
            'snapshot_idx': self.snapshots_executed,
            'timestamp_mono': round(start_mono, 3),
            'duration_ms': dur_ms,
            'returncode': returncode,
            'stdout_size_bytes': stdout_len,
            'stderr_size_bytes': stderr_len
        })

    def get_summary(self) -> Dict[str, Any]:
        durations = [h['duration_ms'] for h in self.history]
        return {
            'total_snapshots': self.snapshots_executed,
            'max_allowed': self.max_total_snapshots,
            'avg_latency_ms': round(sum(durations) / len(durations), 1) if durations else 0.0,
            'max_latency_ms': max(durations) if durations else 0.0,
            'history': self.history
        }


@dataclass
class HitchWindowInvestigationResult:
    hitch_cluster_id: str
    max_interval_ms: float
    cluster_duration_ms: float
    frame_count: int
    cluster_timestamp_mono: float
    snapshots_analyzed: List[ThreadDumpSnapshot]
    render_thread_category: str
    diagnostic_evidence_points: List[str]
    lock_contention_observed: Optional[Dict[str, Any]]
    limitations: List[str]
    confidence: str
    evidence_tier: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            'hitch_cluster_id': self.hitch_cluster_id,
            'max_interval_ms': self.max_interval_ms,
            'cluster_duration_ms': self.cluster_duration_ms,
            'frame_count': self.frame_count,
            'cluster_timestamp_mono': self.cluster_timestamp_mono,
            'snapshots_analyzed': [s.to_dict() for s in self.snapshots_analyzed],
            'render_thread_category': self.render_thread_category,
            'diagnostic_evidence_points': self.diagnostic_evidence_points,
            'lock_contention_observed': self.lock_contention_observed,
            'limitations': self.limitations,
            'confidence': self.confidence,
            'evidence_tier': self.evidence_tier
        }


class HitchWindowThreadInvestigator:
    """
    Performs Phase 14 Hitch-Window Thread-State and Wait Investigation.
    Correlates point-in-time JVM thread dump snapshots with detected hitch clusters.
    """
    @classmethod
    def evaluate_retrospective_session(cls, session_dir: str) -> Dict[str, Any]:
        """
        Evaluates an existing session to determine whether true retrospective thread-state analysis is supported.
        Enforces rule: NEVER fabricate historical thread-state snapshots.
        """
        res = {
            'session_dir': session_dir,
            'historical_thread_dumps_available': False,
            'thread_dump_count': 0,
            'can_perform_retrospective_hitch_investigation': False,
            'explanation': ""
        }
        stream_path = os.path.join(session_dir, "telemetry_stream.jsonl")
        if not os.path.isfile(stream_path):
            res['explanation'] = "telemetry_stream.jsonl not found."
            return res

        dump_count = 0
        with open(stream_path, 'r', encoding='utf-8') as f:
            for line in f:
                try:
                    s = json.loads(line)
                    if s.get('threads', {}).get('raw_thread_dump') or s.get('thread_dump_snapshot'):
                        dump_count += 1
                except Exception:
                    pass

        if dump_count == 0:
            res['explanation'] = (
                "The existing session does not contain recorded Thread.print snapshots around the hitch clusters. "
                "Per Phase 14 invariant, the profiler will NOT fabricate historical thread states. "
                "Live Phase 14 capture with HitchWindowThreadInvestigator is required for targeted thread-state sampling."
            )
            return res

        res['historical_thread_dumps_available'] = True
        res['thread_dump_count'] = dump_count
        res['can_perform_retrospective_hitch_investigation'] = True
        return res

    @classmethod
    def analyze_cluster_window(cls,
                               cluster_id: str,
                               max_interval_ms: float,
                               cluster_duration_ms: float,
                               frame_count: int,
                               cluster_timestamp: float,
                               snapshots: List[ThreadDumpSnapshot]) -> HitchWindowInvestigationResult:
        """
        Synthesizes thread dump snapshots around a specific hitch cluster into a conservative evidence assessment.
        """
        evidence_points: List[str] = []
        limitations: List[str] = [
            "A thread dump is a point-in-time snapshot and cannot establish how long a thread remained in an observed state.",
            "Thread dump execution incurs observable jcmd command latency (recorded explicitly).",
            "JVM garbage collection or safepoint pauses cannot be directly proven without HotSpot GC event logs (-Xlog:gc*)."
        ]

        if not snapshots:
            return HitchWindowInvestigationResult(
                hitch_cluster_id=cluster_id,
                max_interval_ms=max_interval_ms,
                cluster_duration_ms=cluster_duration_ms,
                frame_count=frame_count,
                cluster_timestamp_mono=cluster_timestamp,
                snapshots_analyzed=[],
                render_thread_category=RenderThreadCategory.RENDER_UNKNOWN.value,
                diagnostic_evidence_points=["No thread-state snapshots were captured within the hitch window."],
                lock_contention_observed=None,
                limitations=limitations,
                confidence="UNKNOWN",
                evidence_tier=2
            )

        # Sort snapshots by proximity to cluster timestamp
        snapshots_sorted = sorted(snapshots, key=lambda s: abs(s.timestamp_mono - cluster_timestamp))
        nearest = snapshots_sorted[0]
        offset_ms = round((nearest.timestamp_mono - cluster_timestamp) * 1000.0, 1)

        render_th = nearest.render_thread
        cat = ThreadStateSnapshotParser.classify_render_thread(render_th)

        lock_contention_info = None

        if render_th:
            evidence_points.append(
                f"Nearest thread dump occurred at {offset_ms:+.1f} ms relative to cluster start (command latency: {nearest.command_latency_ms:.1f} ms)."
            )
            evidence_points.append(
                f"Render Thread was observed in state {render_th.java_state} (Category: {cat.value})."
            )

            if render_th.wait_mechanism != WaitMechanism.NONE.value:
                evidence_points.append(f"Render Thread wait mechanism: {render_th.wait_mechanism}.")

            if render_th.lock_owner_name:
                lock_contention_info = {
                    'waiting_on_lock': render_th.waiting_on_object,
                    'lock_class': render_th.waiting_on_class,
                    'owner_thread_name': render_th.lock_owner_name,
                    'owner_thread_os_tid': render_th.lock_owner_tid
                }
                evidence_points.append(
                    f"Render Thread was observed contending for lock <{render_th.waiting_on_object}> owned by '{render_th.lock_owner_name}'."
                )

            if render_th.stack_frames:
                top_3 = render_th.stack_frames[:3]
                evidence_points.append("Top stack frames: " + "; ".join(top_3))
        else:
            evidence_points.append("Render Thread was not identified in the nearest thread dump snapshot.")

        # Determine confidence
        confidence = "LOW"
        if cat in [RenderThreadCategory.RENDER_MONITOR_CONTENTION, RenderThreadCategory.RENDER_PARKED]:
            if abs(offset_ms) <= 250.0:
                confidence = "MEDIUM"
        elif cat == RenderThreadCategory.RENDER_RUNNABLE:
            confidence = "LOW"

        return HitchWindowInvestigationResult(
            hitch_cluster_id=cluster_id,
            max_interval_ms=max_interval_ms,
            cluster_duration_ms=cluster_duration_ms,
            frame_count=frame_count,
            cluster_timestamp_mono=cluster_timestamp,
            snapshots_analyzed=snapshots_sorted,
            render_thread_category=cat.value,
            diagnostic_evidence_points=evidence_points,
            lock_contention_observed=lock_contention_info,
            limitations=limitations,
            confidence=confidence,
            evidence_tier=2
        )
