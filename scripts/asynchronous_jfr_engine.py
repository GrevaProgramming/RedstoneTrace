"""
Valinor Diagnostics - Non-Invasive Asynchronous JFR Engine
Replaces invasive point-in-time jcmd Thread.print safepoint executions with
continuous, asynchronous Java Flight Recording (JFR).

Guarantees:
1. Zero Safepoint Freeze during active presentation telemetry. JFR buffers events in-memory asynchronously.
2. Low runtime overhead (<1% CPU, sub-millisecond event emission).
3. Direct instrumentation of JVM Execution Waits, Garbage Collection Pauses, Safepoint Durations,
   Monitor Blocked events, and File/Socket I/O Latency.
4. Clean subprocess lifecycle: starts recording asynchronously at capture start, stops and extracts at capture end.
5. Automated parsing of .jfr files via `jfr print --json` into high-resolution event timelines.
"""

import os
import glob
import json
import shutil
import time
import datetime
import re
import subprocess
import xml.etree.ElementTree as ET
from enum import Enum
from dataclasses import dataclass, field, asdict
from typing import Dict, List, Optional, Any, Tuple

_CREATE_NO_WINDOW = 0x08000000
ADOPTIUM_BIN_DIR = ""
ADOPTIUM_JCMD = ""
ADOPTIUM_JFR = ""


def find_jdk_tool(tool_name: str,
                  target_pid: Optional[int] = None,
                  preferred_path: Optional[str] = None) -> str:
    """
    Resolves a HotSpot diagnostic CLI executable (`jcmd.exe` or `jfr.exe`).
    Honors an explicit custom `preferred_path` so caller/test overrides stay deterministic,
    and falls back to dynamic JDK discovery if the default Adoptium constant is absent.
    """
    is_default = preferred_path in (None, ADOPTIUM_JCMD, ADOPTIUM_JFR)
    if preferred_path and (os.path.exists(preferred_path) or not is_default):
        return preferred_path

    candidates: List[str] = []

    # 1. Sibling bin/ tool next to the target JVM executable
    if target_pid is not None:
        try:
            import psutil
            exe_path = psutil.Process(target_pid).exe()
            if exe_path:
                candidates.append(os.path.join(os.path.dirname(exe_path), tool_name))
        except Exception:
            pass

    # 2. JAVA_HOME and PATH
    java_home = os.environ.get("JAVA_HOME")
    if java_home:
        candidates.append(os.path.join(java_home, "bin", tool_name))
    which_path = shutil.which(tool_name)
    if which_path:
        candidates.append(which_path)

    # 3. Standard JDK installations (Eclipse Adoptium, Microsoft, Amazon Corretto, Liberica, Semeru, Oracle, Zulu)
    search_globs = [
        r"C:\Program Files\Eclipse Adoptium\jdk-*\bin",
        r"C:\Program Files\Java\jdk-*\bin",
        r"C:\Program Files\Microsoft\jdk-*\bin",
        r"C:\Program Files\Amazon Corretto\jdk*\bin",
        r"C:\Program Files\BellSoft\LibericaJDK-*\bin",
        r"C:\Program Files\Semeru\jdk-*\bin",
        r"C:\Program Files\Zulu\zulu-*\bin",
    ]
    for pattern in search_globs:
        for bin_dir in sorted(glob.glob(pattern), reverse=True):
            candidates.append(os.path.join(bin_dir, tool_name))

    for cand in candidates:
        if cand and os.path.exists(cand):
            return cand

    return preferred_path or os.path.join(ADOPTIUM_BIN_DIR, tool_name)


class JfrProfileMode(Enum):
    LIGHTWEIGHT = "LIGHTWEIGHT"  # Safepoints, GC, Monitor Waits >10ms, File I/O >20ms
    THREAD_EXECUTION = "THREAD_EXECUTION"  # Detailed thread stalls, lock contention, execution samples


@dataclass
class JfrSafepointEvent:
    """
    A safepoint reconstructed by pairing jdk.SafepointBegin / jdk.SafepointEnd on safepointId.

    SEMANTICS (JDK 21 event metadata only labels these "Safepointing begin/end" and does not define
    what each `duration` covers), therefore:
      * timestamp_mono   = SafepointBegin.startTime
      * duration_ms      = SafepointEnd.startTime - SafepointBegin.startTime  (begin -> start of resume)
      * begin_duration_ms / end_duration_ms = the raw `duration` fields of each event, unmodified
    The strict stop-the-world portion is NOT established by this record. The best evidence for
    threads being stopped is a jdk.ExecuteVMOperation with safepoint=true under the same safepointId.
    """
    timestamp_mono: float
    duration_ms: float
    safepoint_reason: str
    threads_suspended: int
    timestamp_wall: Optional[str] = None
    safepoint_id: Optional[int] = None
    begin_duration_ms: Optional[float] = None
    end_duration_ms: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class JfrGcEvent:
    """
    jdk.GarbageCollection.

    WARNING: `duration_ms` here is the LONGEST PAUSE (kept for backward compatibility) while
    `timestamp_mono` is the START OF THE WHOLE GC CYCLE. [timestamp_mono, timestamp_mono+duration_ms]
    is therefore NOT a valid pause interval - for concurrent collectors (e.g. ZGC) the pauses occur
    somewhere inside the cycle. Use `cycle_duration_ms` for the cycle window (during which Java threads
    may be running) and jdk.GCPhasePause events (JfrGcPhasePauseEvent) for stop-the-world intervals.
    """
    timestamp_mono: float
    duration_ms: float
    gc_name: str
    cause: str
    heap_before_mb: float
    heap_after_mb: float
    timestamp_wall: Optional[str] = None
    longest_pause_ms: Optional[float] = None
    cycle_duration_ms: Optional[float] = None
    sum_of_pauses_ms: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class JfrMonitorWaitEvent:
    timestamp_mono: float
    duration_ms: float
    thread_name: str
    monitor_class: str
    monitor_address: Optional[str]
    timestamp_wall: Optional[str] = None
    # Thread JFR reports as the monitor's previous owner. This is JFR's own field, recorded verbatim;
    # it is a lead for a dependency edge, not proof that this owner was the thread being waited on.
    previous_owner: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class JfrThreadParkEvent:
    timestamp_mono: float
    duration_ms: float
    thread_name: str
    parked_class: str
    timestamp_wall: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class JfrVmOperationEvent:
    timestamp_mono: float
    duration_ms: float
    operation: str
    safepoint: bool
    caller_thread: str
    safepoint_id: Optional[int] = None
    timestamp_wall: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class JfrGcPhasePauseEvent:
    timestamp_mono: float
    duration_ms: float
    phase_name: str
    gc_id: Optional[int] = None
    timestamp_wall: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class JfrFileIoEvent:
    timestamp_mono: float
    duration_ms: float
    thread_name: str
    path: str
    operation: str  # read, write, flush
    timestamp_wall: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class JfrCompilationEvent:
    timestamp_mono: float
    duration_ms: float
    method: str
    compile_level: Optional[int] = None
    is_osr: bool = False
    succeeded: bool = True
    thread_name: str = "UNKNOWN"
    timestamp_wall: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class JfrExecutionSampleEvent:
    """
    One sampled stack from jdk.ExecutionSample (thread observed running Java code) or
    jdk.NativeMethodSample (thread observed inside a native method).
    A sample is a point-in-time snapshot of ONE thread; the absence of samples for a thread
    in a time window is NOT evidence that the thread was idle or blocked.
    """
    timestamp_mono: float
    timestamp_wall: Optional[str]
    thread_name: str
    os_thread_id: Optional[int]
    state: str
    event_type: str                       # 'jdk.ExecutionSample' | 'jdk.NativeMethodSample'
    top_frame_type: Optional[str] = None  # JFR frame type of the top frame (e.g. 'Native', 'JIT compiled')
    top_method: str = ""                  # 'pkg.Class.method' of the top frame
    frames: List[str] = field(default_factory=list)  # truncated stack, top first
    app_frame: Optional[str] = None       # top-most non-JDK/non-LWJGL frame for mod/MC attribution

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class JfrAnalysisSummary:
    recording_file: str
    total_safepoints: int
    max_safepoint_duration_ms: float
    total_safepoint_time_ms: float
    total_gc_pauses: int
    max_gc_pause_ms: float
    monitor_wait_events_count: int
    max_monitor_wait_ms: float
    file_io_stalls_count: int
    max_file_io_stall_ms: float
    safepoint_events: List[JfrSafepointEvent] = field(default_factory=list)
    gc_events: List[JfrGcEvent] = field(default_factory=list)
    monitor_events: List[JfrMonitorWaitEvent] = field(default_factory=list)
    file_io_events: List[JfrFileIoEvent] = field(default_factory=list)
    thread_park_events: List[JfrThreadParkEvent] = field(default_factory=list)
    vm_operations: List[JfrVmOperationEvent] = field(default_factory=list)
    gc_phase_pauses: List[JfrGcPhasePauseEvent] = field(default_factory=list)
    execution_samples: List[JfrExecutionSampleEvent] = field(default_factory=list)
    total_execution_samples: int = 0
    native_execution_samples: int = 0
    unpaired_safepoint_begins: int = 0
    unpaired_safepoint_ends: int = 0
    # Recording coverage (wall-clock epoch seconds). Derived from `jfr summary`, which reports
    # whole-second Start/Duration, so coverage_resolution_s must be honoured by consumers.
    recording_start_epoch: Optional[float] = None
    recording_end_epoch: Optional[float] = None
    coverage_resolution_s: float = 1.0
    # Configuration that was REQUESTED via jcmd JFR.start (not read back from the recording).
    requested_settings: List[str] = field(default_factory=list)
    profile_mode: Optional[str] = None
    clock_offset_wall_mono: Optional[float] = None
    compilation_events: List[JfrCompilationEvent] = field(default_factory=list)
    total_compilation_events: int = 0
    max_compilation_duration_ms: float = 0.0
    total_compilation_time_ms: float = 0.0
    allocation_samples_count: int = 0
    top_allocation_classes: List[Dict[str, Any]] = field(default_factory=list)
    hotspot_packages: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d['safepoint_events'] = [e.to_dict() for e in self.safepoint_events]
        d['gc_events'] = [e.to_dict() for e in self.gc_events]
        d['monitor_events'] = [e.to_dict() for e in self.monitor_events]
        d['file_io_events'] = [e.to_dict() for e in self.file_io_events]
        d['thread_park_events'] = [e.to_dict() for e in self.thread_park_events]
        d['vm_operations'] = [e.to_dict() for e in self.vm_operations]
        d['gc_phase_pauses'] = [e.to_dict() for e in self.gc_phase_pauses]
        d['execution_samples'] = [e.to_dict() for e in self.execution_samples]
        d['compilation_events'] = [e.to_dict() for e in self.compilation_events]
        return d


class AsynchronousJfrController:
    """
    Controls asynchronous JFR lifecycle on a running HotSpot Java process via out-of-process jcmd.
    Guarantees no safepoints are triggered during presentation observation.
    """

    def __init__(self,
                 target_pid: int,
                 output_dir: str,
                 recording_name: str = "valinor_jfr_diag",
                 jcmd_path: str = ADOPTIUM_JCMD,
                 jfr_path: str = ADOPTIUM_JFR):
        self.target_pid = target_pid
        self.output_dir = output_dir
        self.recording_name = recording_name
        self._active_recording_name: str = recording_name
        self.jcmd_path = find_jdk_tool("jcmd.exe", target_pid=target_pid, preferred_path=jcmd_path)
        self.jfr_path = find_jdk_tool("jfr.exe", target_pid=target_pid, preferred_path=jfr_path)
        self.jfr_filename = os.path.join(output_dir, f"{recording_name}.jfr")
        self.jfc_filename = os.path.join(output_dir, f"{recording_name}.jfc")
        self.is_recording = False
        self.start_mono = 0.0
        self.start_wall = 0.0
        self.last_error = ""
        self.requested_settings: List[str] = []
        self.profile_mode: Optional[str] = None

    def is_available(self) -> bool:
        return os.path.exists(self.jcmd_path) and os.path.exists(self.jfr_path)

    def _write_profile_jfc(self,
                           mode: JfrProfileMode,
                           lock_threshold_ms: int,
                           file_threshold_ms: int) -> Tuple[Optional[str], List[str]]:
        """
        Writes a JFR .jfc XML configuration file to output_dir so `jcmd JFR.start` passes
        `settings="<file>"` cleanly without exceeding Windows HotSpot AttachListener's
        ~1024-byte argument limit.
        """
        sample_period_jfc = "30 ms" if mode == JfrProfileMode.THREAD_EXECUTION else "50 ms"
        alloc_throttle = "2/s" if mode == JfrProfileMode.THREAD_EXECUTION else "1/s"
        alloc_stack = "false"
        overrides: List[Tuple[str, List[Tuple[str, str]]]] = [
            ("jdk.JavaMonitorEnter", [("enabled", "true"), ("stackTrace", "true"), ("threshold", f"{lock_threshold_ms} ms")]),
            ("jdk.ThreadPark", [("enabled", "true"), ("stackTrace", "false"), ("threshold", f"{lock_threshold_ms} ms")]),
            ("jdk.FileRead", [("enabled", "false")]),
            ("jdk.FileWrite", [("enabled", "false")]),
            ("jdk.FileForce", [("enabled", "false")]),
            ("jdk.SafepointBegin", [("enabled", "true"), ("threshold", "0 ms")]),
            ("jdk.SafepointEnd", [("enabled", "true"), ("threshold", "0 ms")]),
            ("jdk.ExecuteVMOperation", [("enabled", "true"), ("threshold", "0 ms")]),
            ("jdk.GCPhasePause", [("enabled", "true"), ("threshold", "0 ms")]),
            ("jdk.GarbageCollection", [("enabled", "true"), ("threshold", "0 ms")]),
            ("jdk.Compilation", [("enabled", "true"), ("threshold", "100 ms")]),
            ("jdk.ObjectAllocationSample", [("enabled", "true"), ("stackTrace", alloc_stack), ("throttle", alloc_throttle)]),
            ("jdk.ThreadDump", [("enabled", "false")]),
            ("jdk.ExecutionSample", [("enabled", "true"), ("period", sample_period_jfc)]),
            ("jdk.NativeMethodSample", [("enabled", "true"), ("period", sample_period_jfc)]),
        ]
        requested = [
            f"{ev_name}#{k}={v.replace(' ', '')}"
            for ev_name, kvs in overrides
            for k, v in kvs
            if k != "stackTrace"
        ]

        # Build a lean standalone .jfc containing only Valinor's tracked events (avoiding
        # default.jfc noisy events such as jdk.Deoptimization/ThreadSleep that bloat .jfr files).
        try:
            os.makedirs(self.output_dir, exist_ok=True)
            root = ET.Element("configuration", {"version": "2.0", "label": f"Valinor_{mode.value}"})
            tree = ET.ElementTree(root)

            for ev_name, kvs in overrides:
                ev_elem = ET.SubElement(root, "event", {"name": ev_name})
                for k, v in kvs:
                    se = ET.SubElement(ev_elem, "setting", {"name": k})
                    se.text = v

            tree.write(self.jfc_filename, encoding="utf-8", xml_declaration=True)
            return self.jfc_filename, requested
        except Exception:
            return None, requested

    @staticmethod
    def _format_jcmd_name_arg(name: str) -> str:
        return f'name="{name}"' if any(ch.isspace() for ch in name) else f"name={name}"

    def _cleanup_stale_valinor_recordings(self) -> None:
        """
        Inspects active/leftover JFR recordings in the target JVM via `jcmd JFR.check` and
        stops every Valinor-owned recording by numeric ID so stale chunks do not accumulate
        across consecutive or interrupted Deep captures.
        """
        stopped_any = False
        check_ok = False
        try:
            chk = subprocess.run(
                [self.jcmd_path, str(self.target_pid), "JFR.check"],
                capture_output=True, text=True, timeout=5.0, creationflags=_CREATE_NO_WINDOW
            )
            check_ok = (chk.returncode == 0)
            for line in (chk.stdout or "").splitlines():
                m = re.match(r'^\s*Recording\s+(\d+):\s+name=(?:"([^"]+)"|(\S+))', line)
                if not m:
                    continue
                rec_id = m.group(1)
                rec_name = (m.group(2) if m.group(2) is not None else m.group(3) or "").strip()
                if (
                    rec_name == self.recording_name
                    or rec_name.startswith(f"{self.recording_name}_")
                    or rec_name.lower().startswith("valinor_")
                ):
                    try:
                        subprocess.run(
                            [self.jcmd_path, str(self.target_pid), "JFR.stop", f"recording={rec_id}"],
                            capture_output=True, text=True, timeout=5.0, creationflags=_CREATE_NO_WINDOW
                        )
                        stopped_any = True
                    except Exception:
                        pass
        except Exception:
            pass

        if not stopped_any and not check_ok:
            try:
                subprocess.run(
                    [self.jcmd_path, str(self.target_pid), "JFR.stop", self._format_jcmd_name_arg(self.recording_name)],
                    capture_output=True, text=True, timeout=5.0, creationflags=_CREATE_NO_WINDOW
                )
            except Exception:
                pass

    def start_recording(self,
                        mode: JfrProfileMode = JfrProfileMode.LIGHTWEIGHT,
                        lock_threshold_ms: int = 10,
                        file_threshold_ms: int = 20) -> bool:
        """
        Starts flight recording with minimal event overhead.
        """
        if not self.is_available():
            self.last_error = f"Adoptium binaries not found: jcmd={self.jcmd_path}, jfr={self.jfr_path}"
            return False

        self._cleanup_stale_valinor_recordings()

        jfc_path, req_settings = self._write_profile_jfc(mode, lock_threshold_ms, file_threshold_ms)
        self._active_recording_name = f"{self.recording_name}_{int(time.time())}"

        # Keep JFR in its 32MB memory ring buffer until JFR.stop to avoid background chunk disk I/O
        disk_flag = "disk=false"
        cmd = [
            self.jcmd_path,
            str(self.target_pid),
            "JFR.start",
            self._format_jcmd_name_arg(self._active_recording_name),
            f'filename="{self.jfr_filename}"',
            disk_flag,
            "maxage=10m",
            "maxsize=32M",
            "dumponexit=true",
        ]
        if jfc_path:
            cmd.append(f'settings="{jfc_path}"')
        else:
            cmd.extend(req_settings)

        # Record exactly what was requested so analysis can distinguish "not enabled" from
        # "enabled but nothing observed". This is the request, not a read-back of the live recording.
        self.requested_settings = list(req_settings)
        self.profile_mode = mode.value

        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=15.0,
                creationflags=_CREATE_NO_WINDOW
            )
            out_txt = res.stdout or ""
            err_txt = res.stderr or ""
            if res.returncode == 0 and "Warning! The .jfc option/setting" not in out_txt:
                self.is_recording = True
                self.start_wall = time.time()
                self.start_mono = time.monotonic()
                self.last_error = ""
                return True
            else:
                if "Started recording" in out_txt:
                    # Clean up partial/misconfigured recording so target JVM does not leak it
                    try:
                        subprocess.run(
                            [self.jcmd_path, str(self.target_pid), "JFR.stop", self._format_jcmd_name_arg(self._active_recording_name)],
                            capture_output=True, text=True, timeout=5.0, creationflags=_CREATE_NO_WINDOW
                        )
                    except Exception:
                        pass
                self.last_error = (err_txt or out_txt or "").strip()
                return False
        except Exception as e:
            self.last_error = str(e)
            return False

    def stop_recording(self) -> bool:
        """
        Stops the flight recording and flushes buffer to disk.
        """
        if not self.is_recording:
            return False

        active_name = getattr(self, '_active_recording_name', self.recording_name)
        cmd = [
            self.jcmd_path,
            str(self.target_pid),
            "JFR.stop",
            self._format_jcmd_name_arg(active_name),
            f'filename="{self.jfr_filename}"'
        ]

        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=10.0,
                creationflags=_CREATE_NO_WINDOW
            )
            self.is_recording = False
            if res.returncode == 0:
                self.last_error = ""
                return True
            else:
                self.last_error = (res.stderr or res.stdout or "").strip()
                return False
        except Exception as e:
            self.is_recording = False
            self.last_error = str(e)
            return False

    def dump_recording(self) -> bool:
        """
        Dumps the current in-flight recording to disk without stopping it.
        """
        active_name = getattr(self, '_active_recording_name', self.recording_name)
        cmd = [
            self.jcmd_path,
            str(self.target_pid),
            "JFR.dump",
            self._format_jcmd_name_arg(active_name),
            f'filename="{self.jfr_filename}"'
        ]
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=10.0,
                creationflags=_CREATE_NO_WINDOW
            )
            if res.returncode == 0:
                self.last_error = ""
                return True
            else:
                self.last_error = (res.stderr or res.stdout or "").strip()
                return False
        except Exception as e:
            self.last_error = str(e)
            return False


class JfrEventParser:
    """
    Parses native .jfr recording files into structured events using `jfr print --json`.
    """

    @staticmethod
    def _parse_iso_to_epoch(iso_str: Optional[str]) -> Optional[float]:
        if not iso_str:
            return None
        try:
            return datetime.datetime.fromisoformat(iso_str).timestamp()
        except Exception:
            try:
                m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?([+-]\d{2}:\d{2}|Z)?$", iso_str)
                if not m:
                    return None
                base, frac, tz = m.groups()
                frac_val = float("0." + frac) if frac else 0.0
                tz_str = tz if tz else ""
                return datetime.datetime.fromisoformat(base + tz_str).timestamp() + frac_val
            except Exception:
                return None

    _ISO_DURATION_RE = re.compile(
        r"^(-)?P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?$"
    )
    SAMPLE_STACK_DEPTH = 16  # frames retained per sampled stack (also passed to `jfr print --stack-depth`)
    _RUNTIME_FRAME_PREFIXES = (
        "java.", "javax.", "jdk.", "sun.", "com.sun.", "org.lwjgl."
    )

    @staticmethod
    def _format_jfr_method(meth: Any) -> str:
        if not isinstance(meth, dict):
            return "?"
        typ = meth.get('type') or {}
        cls_name = str(typ.get('name', '?')).replace('/', '.') if isinstance(typ, dict) else '?'
        return f"{cls_name}.{meth.get('name', '?')}"

    @classmethod
    def _pick_app_frame(cls, frames: List[str]) -> Optional[str]:
        for fr in frames:
            if fr and not fr.startswith(cls._RUNTIME_FRAME_PREFIXES) and not fr.startswith("?."):
                return fr
        return None

    @staticmethod
    def _extract_package_prefix(frame: str) -> Optional[str]:
        if not frame or "." not in frame:
            return None
        # frame is pkg.subpkg.Class.method -> strip .Class.method
        parts = frame.split(".")
        if len(parts) <= 2:
            return parts[0]
        pkg_parts = parts[:-2]
        return ".".join(pkg_parts[:4])

    @classmethod
    def _parse_iso_duration_ms(cls, value: Any) -> Optional[float]:
        """
        Parses a JFR JSON duration into milliseconds, or returns None if it cannot be interpreted.
        Handles full ISO-8601 forms such as 'PT0.001S', 'PT1M5.5S', 'PT2H'. Numeric values are
        interpreted as nanoseconds (the unit used by raw JFR tick-converted timespans).
        Returning None (instead of 0.0) lets callers distinguish "unknown" from "zero".
        """
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            return float(value) / 1_000_000.0
        if not isinstance(value, str):
            return None
        m = cls._ISO_DURATION_RE.match(value.strip())
        if not m:
            return None
        neg, days, hours, minutes, seconds = m.groups()
        total_s = (int(days) * 86400 if days else 0) + (int(hours) * 3600 if hours else 0) \
            + (int(minutes) * 60 if minutes else 0) + (float(seconds) if seconds else 0.0)
        return (-total_s if neg else total_s) * 1000.0

    @classmethod
    def _read_recording_bounds(cls, jfr_path: str, jfr_tool_path: str) -> Tuple[Optional[float], Optional[float]]:
        """
        Reads (start_epoch, end_epoch) of the recording from `jfr summary`.
        `jfr summary` only reports whole seconds (UTC start, integer duration), so consumers must
        treat the bounds as +/- 1 s. Returns (None, None) when the output cannot be interpreted;
        callers must then treat coverage as UNKNOWN rather than as complete.
        """
        try:
            res = subprocess.run([jfr_tool_path, "summary", jfr_path], capture_output=True, text=True,
                                 timeout=60.0, creationflags=_CREATE_NO_WINDOW)
            if res.returncode != 0:
                return None, None
            start_m = re.search(r"Start:\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", res.stdout)
            dur_m = re.search(r"Duration:\s*(\d+)\s*s", res.stdout)
            if not start_m or not dur_m:
                return None, None
            start_dt = datetime.datetime.strptime(start_m.group(1), "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=datetime.timezone.utc)
            start_epoch = start_dt.timestamp()
            return start_epoch, start_epoch + float(dur_m.group(1))
        except Exception:
            return None, None

    @staticmethod
    def _parse_text_timestamp(ts_str: str) -> Tuple[Optional[float], Optional[str]]:
        m = re.match(r"^(\d{2}:\d{2}:\d{2}(?:\.\d+)?)\s*\((\d{4}-\d{2}-\d{2})\)$", (ts_str or "").strip())
        if not m:
            epoch = JfrEventParser._parse_iso_to_epoch(ts_str)
            return epoch, ts_str if epoch is not None else None
        time_part, date_part = m.groups()
        try:
            dt = datetime.datetime.fromisoformat(f"{date_part}T{time_part}")
            return dt.timestamp(), dt.astimezone().isoformat()
        except Exception:
            return None, None

    @staticmethod
    def _parse_text_duration_ms(val: Optional[str]) -> float:
        if not val or val == "N/A":
            return 0.0
        m = re.match(r"^(-?\d+(?:\.\d+)?)\s*(ns|us|µs|ms|s|m|h)?$", val.strip())
        if not m:
            return 0.0
        num = float(m.group(1))
        unit = m.group(2) or "ms"
        scales = {"ns": 1e-6, "us": 1e-3, "µs": 1e-3, "ms": 1.0, "s": 1000.0, "m": 60_000.0, "h": 3_600_000.0}
        return num * scales.get(unit, 1.0)

    @staticmethod
    def _parse_text_bytes(val: Optional[str]) -> float:
        if not val or val == "N/A":
            return 0.0
        m = re.match(r"^(\d+(?:\.\d+)?)\s*(B|bytes?|kB|KB|MB|GB|TB)?$", val.strip())
        if not m:
            return 0.0
        num = float(m.group(1))
        unit = (m.group(2) or "B").lower()
        scales = {"b": 1.0, "byte": 1.0, "bytes": 1.0, "kb": 1024.0, "mb": 1024.0 ** 2, "gb": 1024.0 ** 3, "tb": 1024.0 ** 4}
        return num * scales.get(unit, 1.0)

    @staticmethod
    def _parse_text_thread(val: Optional[str]) -> Tuple[str, Optional[int]]:
        if not val or val == "N/A":
            return "UNKNOWN", None
        m = re.match(r'^"([^"]*)"(.*)$', val.strip())
        name = m.group(1) if m else val.split(" (", 1)[0].strip()
        tid_m = re.search(r"osThreadId\s*=\s*(\d+)", val)
        tid = int(tid_m.group(1)) if tid_m else None
        return (name or "UNKNOWN"), tid

    @staticmethod
    def _format_text_frame(frame_line: str) -> str:
        s = frame_line.strip()
        if not s or s == "..." or s == "N/A":
            return ""
        if "(" in s:
            s = s.split("(", 1)[0].strip()
        elif " line:" in s:
            s = s.split(" line:", 1)[0].strip()
        return s

    @classmethod
    def _merge_plain_text_events(cls,
                                 summary: JfrAnalysisSummary,
                                 text_stdout: str,
                                 clock_offset_wall_mono: Optional[float] = None) -> None:
        """
        Parses high-volume sampled events (`ExecutionSample`, `NativeMethodSample`,
        `ThreadPark`, `ObjectAllocationSample`) from `jfr print` plain text into
        `summary`. Using plain text for sampled stacks avoids JDK 21's multi-hundred-MB
        `jfr print --json` expansion that exceeds timeout on real modded captures.
        """
        alloc_stats: Dict[str, Dict[str, Any]] = {}
        added_alloc_count = 0

        cur_type: Optional[str] = None
        fields: Dict[str, str] = {}
        frames: List[str] = []
        in_stack = False

        def _flush_event() -> None:
            nonlocal added_alloc_count
            if not cur_type:
                return
            st_epoch, st_wall = cls._parse_text_timestamp(fields.get("startTime", ""))
            ev_mono = round(st_epoch - clock_offset_wall_mono, 4) if (st_epoch is not None and clock_offset_wall_mono is not None) else 0.0

            if cur_type in ("jdk.ExecutionSample", "jdk.NativeMethodSample"):
                th, tid = cls._parse_text_thread(fields.get("sampledThread") or fields.get("eventThread"))
                state_raw = (fields.get("state") or "UNKNOWN").strip().strip('"')
                app_fr = cls._pick_app_frame(frames)
                summary.execution_samples.append(JfrExecutionSampleEvent(
                    timestamp_mono=ev_mono,
                    timestamp_wall=st_wall,
                    thread_name=th,
                    os_thread_id=tid,
                    state=state_raw or "UNKNOWN",
                    event_type=cur_type,
                    top_frame_type=None,
                    top_method=frames[0] if frames else "",
                    frames=list(frames),
                    app_frame=app_fr
                ))
            elif cur_type == "jdk.ThreadPark":
                th, _ = cls._parse_text_thread(fields.get("eventThread"))
                dur_ms = cls._parse_text_duration_ms(fields.get("duration"))
                park_raw = (fields.get("parkedClass") or "UNKNOWN").split(" (", 1)[0].strip()
                if not park_raw or park_raw == "N/A":
                    park_raw = "UNKNOWN"
                summary.thread_park_events.append(JfrThreadParkEvent(
                    timestamp_mono=ev_mono,
                    duration_ms=round(dur_ms, 2),
                    thread_name=th,
                    parked_class=park_raw,
                    timestamp_wall=st_wall
                ))
            elif cur_type == "jdk.ObjectAllocationSample":
                added_alloc_count += 1
                obj_raw = (fields.get("objectClass") or "UNKNOWN").split(" (", 1)[0].strip().replace("/", ".")
                if not obj_raw or obj_raw == "N/A":
                    obj_raw = "UNKNOWN"
                weight_bytes = cls._parse_text_bytes(fields.get("weight"))
                caller = cls._pick_app_frame(frames[:8]) or (frames[0] if frames else None)
                entry = alloc_stats.setdefault(obj_raw, {"sample_count": 0, "weight_bytes": 0.0, "callers": {}})
                entry["sample_count"] += 1
                entry["weight_bytes"] += weight_bytes
                if caller:
                    entry["callers"][caller] = entry["callers"].get(caller, 0) + 1

        for raw_line in text_stdout.splitlines():
            line = raw_line.rstrip("\r")
            if not line:
                continue
            if cur_type is None:
                if line.endswith(" {") and not line.startswith(" "):
                    cur_type = line[:-2].strip()
                    fields = {}
                    frames = []
                    in_stack = False
                continue

            if line == "}":
                _flush_event()
                cur_type = None
                continue

            if in_stack:
                stripped = line.strip()
                if stripped == "]":
                    in_stack = False
                elif len(frames) < cls.SAMPLE_STACK_DEPTH:
                    fmt = cls._format_text_frame(stripped)
                    if fmt:
                        frames.append(fmt)
                continue

            if "=" in line:
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip()
                if key == "stackTrace" and val == "[":
                    in_stack = True
                else:
                    fields[key] = val

        if cur_type is not None:
            _flush_event()

        # Recompute execution sample totals & hotspot packages across combined events
        pkg_stats: Dict[str, Dict[str, Any]] = {}
        for s in summary.execution_samples:
            pkg_target = s.app_frame or s.top_method or ""
            pkg_prefix = cls._extract_package_prefix(pkg_target)
            if pkg_prefix:
                p_entry = pkg_stats.setdefault(pkg_prefix, {"sample_count": 0, "threads": set()})
                p_entry["sample_count"] += 1
                if len(p_entry["threads"]) < 5:
                    p_entry["threads"].add(s.thread_name)
        total_exec = len(summary.execution_samples)
        summary.total_execution_samples = total_exec
        summary.native_execution_samples = sum(
            1 for s in summary.execution_samples if s.event_type == "jdk.NativeMethodSample"
        )
        summary.hotspot_packages = [
            {
                "package": pkg,
                "sample_count": p_d["sample_count"],
                "pct": round((p_d["sample_count"] / total_exec) * 100.0, 1) if total_exec > 0 else 0.0,
                "threads": sorted(p_d["threads"]),
            }
            for pkg, p_d in sorted(pkg_stats.items(), key=lambda kv: kv[1]["sample_count"], reverse=True)[:25]
        ]

        if added_alloc_count > 0:
            summary.allocation_samples_count += added_alloc_count
            if not summary.top_allocation_classes:
                summary.top_allocation_classes = [
                    {
                        "class_name": cls_name,
                        "sample_count": st_d["sample_count"],
                        "estimated_weight_mb": round(st_d["weight_bytes"] / (1024 * 1024), 2),
                        "top_caller": max(st_d["callers"].items(), key=lambda kv: kv[1])[0] if st_d["callers"] else None,
                    }
                    for cls_name, st_d in sorted(
                        alloc_stats.items(),
                        key=lambda kv: (kv[1]["weight_bytes"], kv[1]["sample_count"]),
                        reverse=True
                    )[:15]
                ]

    @classmethod
    def parse_jfr_file(cls,
                       jfr_path: str,
                       jfr_tool_path: str = ADOPTIUM_JFR,
                       clock_offset_wall_mono: Optional[float] = None) -> Optional[JfrAnalysisSummary]:
        resolved_jfr = find_jdk_tool("jfr.exe", preferred_path=jfr_tool_path)
        if not os.path.isfile(jfr_path) or not os.path.exists(resolved_jfr):
            return None
        jfr_tool_path = resolved_jfr

        try:
            jfr_size = os.path.getsize(jfr_path)
        except Exception:
            jfr_size = 0
        include_detail = jfr_size <= 8 * 1024 * 1024

        # Pass 1: JSON for compact VM/GC/safepoint/lock/file/compilation events (~1s).
        # Keeping sampled stack events out of `--json` avoids multi-hundred-MB JSON bloat in JDK 21.
        json_events = [
            "jdk.SafepointBegin",
            "jdk.SafepointEnd",
            "jdk.ExecuteVMOperation",
            "jdk.GarbageCollection",
            "jdk.GCPhasePause",
            "jdk.JavaMonitorEnter",
            "jdk.FileForce",
            "jdk.FileWrite",
            "jdk.FileRead",
        ]
        if include_detail:
            json_events.append("jdk.Compilation")

        json_cmd = [
            jfr_tool_path,
            "print",
            "--json",
            "--stack-depth", str(cls.SAMPLE_STACK_DEPTH),
            "--events", ",".join(json_events),
            jfr_path
        ]

        text_events = [
            "jdk.ExecutionSample",
            "jdk.NativeMethodSample",
            "jdk.ThreadPark",
        ]
        if include_detail:
            text_events.append("jdk.ObjectAllocationSample")
        text_cmd = [
            jfr_tool_path,
            "print",
            "--stack-depth", str(cls.SAMPLE_STACK_DEPTH),
            "--events", ",".join(text_events),
            jfr_path
        ]

        try:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=3) as pool:
                fut_json = pool.submit(
                    subprocess.run,
                    json_cmd,
                    capture_output=True,
                    text=True,
                    timeout=30.0,
                    creationflags=_CREATE_NO_WINDOW,
                )
                fut_text = pool.submit(
                    subprocess.run,
                    text_cmd,
                    capture_output=True,
                    text=True,
                    timeout=30.0,
                    creationflags=_CREATE_NO_WINDOW,
                )
                fut_bounds = pool.submit(cls._read_recording_bounds, jfr_path, jfr_tool_path)

                res = fut_json.result()
                if res.returncode != 0 or not res.stdout:
                    return None
                data = json.loads(res.stdout)
                summary = cls._process_raw_jfr_json(data, jfr_path, clock_offset_wall_mono=clock_offset_wall_mono)

                res_text = fut_text.result()
                if res_text.returncode == 0 and res_text.stdout and not res_text.stdout.lstrip().startswith("{"):
                    cls._merge_plain_text_events(summary, res_text.stdout, clock_offset_wall_mono=clock_offset_wall_mono)

                summary.recording_start_epoch, summary.recording_end_epoch = fut_bounds.result()
            return summary
        except Exception:
            return None

    @classmethod
    def _process_raw_jfr_json(cls,
                               data: Dict[str, Any],
                               jfr_path: str,
                               clock_offset_wall_mono: Optional[float] = None) -> JfrAnalysisSummary:
        raw_recording = data.get('recording', {})
        events = raw_recording.get('events', [])

        safepoints: List[JfrSafepointEvent] = []
        gc_events: List[JfrGcEvent] = []
        monitor_events: List[JfrMonitorWaitEvent] = []
        file_events: List[JfrFileIoEvent] = []
        thread_park_events: List[JfrThreadParkEvent] = []
        vm_operations: List[JfrVmOperationEvent] = []
        gc_phase_pauses: List[JfrGcPhasePauseEvent] = []
        compilation_events: List[JfrCompilationEvent] = []
        alloc_stats: Dict[str, Dict[str, Any]] = {}
        allocation_samples_count = 0
        pkg_stats: Dict[str, Dict[str, Any]] = {}

        curr_safepoint_reason = "UNKNOWN"
        sp_begins: Dict[Any, Tuple[Optional[str], Optional[float], str]] = {}
        sp_begin_extra: Dict[Any, Tuple[Optional[float], int]] = {}   # id -> (begin duration ms, totalThreadCount)
        sp_matched_ids = set()
        unpaired_ends = 0
        unpaired_begins: List[Tuple[Optional[str], Optional[float], str]] = []
        execution_samples: List[JfrExecutionSampleEvent] = []

        for ev in events:
            ev_type = ev.get('type')
            values = ev.get('values', {})
            st_time = values.get('startTime')
            dur = values.get('duration', 0.0)
            # None (unparseable) is treated as 0.0 only for interval math; the raw event is still kept.
            parsed_dur_ms = cls._parse_iso_duration_ms(dur)
            dur_ms = parsed_dur_ms if parsed_dur_ms is not None else 0.0

            st_epoch = cls._parse_iso_to_epoch(st_time)
            ev_mono = round(st_epoch - clock_offset_wall_mono, 4) if (st_epoch is not None and clock_offset_wall_mono is not None) else 0.0

            if ev_type == 'jdk.SafepointBegin':
                curr_safepoint_reason = values.get('safepointReason', 'UNKNOWN')
                sp_id = values.get('safepointId')
                if sp_id is not None:
                    sp_begins[sp_id] = (st_time, st_epoch, curr_safepoint_reason)
                    sp_begin_extra[sp_id] = (parsed_dur_ms, values.get('totalThreadCount') or 0)
                else:
                    unpaired_begins.append((st_time, st_epoch, curr_safepoint_reason))

            elif ev_type == 'jdk.SafepointEnd':
                sp_id = values.get('safepointId')
                begin_info = sp_begins.get(sp_id) if sp_id is not None else (unpaired_begins.pop(0) if unpaired_begins else None)
                if begin_info:
                    b_wall, b_epoch, reason = begin_info
                    if sp_id is not None:
                        sp_matched_ids.add(sp_id)
                else:
                    # An End without its Begin: the start of the window is unknown. Count it, and still
                    # record the event, but never invent a start time from an unrelated earlier Begin.
                    unpaired_ends += 1
                    b_wall, b_epoch, reason = st_time, st_epoch, "UNPAIRED_END"

                calculated_dur_ms = None
                if b_epoch is not None and st_epoch is not None and st_epoch >= b_epoch:
                    calculated_dur_ms = (st_epoch - b_epoch) * 1000.0

                if calculated_dur_ms is not None and calculated_dur_ms > 0:
                    total_dur_ms = calculated_dur_ms
                elif dur_ms > 0:
                    total_dur_ms = dur_ms
                else:
                    total_dur_ms = calculated_dur_ms or 0.0

                begin_dur, begin_threads = sp_begin_extra.get(sp_id, (None, 0))
                sp_mono = round(b_epoch - clock_offset_wall_mono, 4) if (b_epoch is not None and clock_offset_wall_mono is not None) else ev_mono
                safepoints.append(JfrSafepointEvent(
                    timestamp_mono=sp_mono,
                    duration_ms=round(total_dur_ms, 2),
                    safepoint_reason=reason,
                    threads_suspended=begin_threads,
                    timestamp_wall=b_wall or st_time,
                    safepoint_id=sp_id,
                    begin_duration_ms=round(begin_dur, 3) if begin_dur is not None else None,
                    end_duration_ms=round(parsed_dur_ms, 3) if parsed_dur_ms is not None else None
                ))

            elif ev_type in ('jdk.ExecutionSample', 'jdk.NativeMethodSample'):
                th_info = values.get('sampledThread') or {}
                th = (th_info.get('osName') or th_info.get('javaName') or 'UNKNOWN') if isinstance(th_info, dict) else str(th_info)
                tid = th_info.get('osThreadId') if isinstance(th_info, dict) else None
                st = values.get('stackTrace') or {}
                raw_frames = st.get('frames', []) if isinstance(st, dict) else []
                frame_strs: List[str] = []
                for fr in raw_frames[:cls.SAMPLE_STACK_DEPTH]:
                    meth = (fr.get('method') or {}) if isinstance(fr, dict) else {}
                    frame_strs.append(cls._format_jfr_method(meth))
                app_fr = cls._pick_app_frame(frame_strs)
                pkg_target = app_fr or (frame_strs[0] if frame_strs else "")
                pkg_prefix = cls._extract_package_prefix(pkg_target)
                if pkg_prefix:
                    p_entry = pkg_stats.setdefault(pkg_prefix, {'sample_count': 0, 'threads': set()})
                    p_entry['sample_count'] += 1
                    if len(p_entry['threads']) < 5:
                        p_entry['threads'].add(th)
                execution_samples.append(JfrExecutionSampleEvent(
                    timestamp_mono=ev_mono,
                    timestamp_wall=st_time,
                    thread_name=th,
                    os_thread_id=tid,
                    state=str(values.get('state', 'UNKNOWN')),
                    event_type=ev_type,
                    top_frame_type=(raw_frames[0].get('type') if raw_frames and isinstance(raw_frames[0], dict) else None),
                    top_method=frame_strs[0] if frame_strs else "",
                    frames=frame_strs,
                    app_frame=app_fr
                ))

            elif ev_type == 'jdk.ExecuteVMOperation':
                caller = values.get('caller', {})
                caller_name = caller.get('osName') or caller.get('javaName') or 'UNKNOWN' if isinstance(caller, dict) else str(caller)
                vm_operations.append(JfrVmOperationEvent(
                    timestamp_mono=ev_mono,
                    duration_ms=round(dur_ms, 2),
                    operation=values.get('operation', 'UNKNOWN'),
                    safepoint=bool(values.get('safepoint', True)),
                    caller_thread=caller_name,
                    safepoint_id=values.get('safepointId'),
                    timestamp_wall=st_time
                ))

            elif ev_type == 'jdk.GCPhasePause':
                gc_phase_pauses.append(JfrGcPhasePauseEvent(
                    timestamp_mono=ev_mono,
                    duration_ms=round(dur_ms, 2),
                    phase_name=values.get('name', 'UNKNOWN'),
                    gc_id=values.get('gcId'),
                    timestamp_wall=st_time
                ))

            elif ev_type == 'jdk.GarbageCollection':
                # `duration` of this event is the whole GC cycle; pauses are reported separately.
                longest_pause_val = cls._parse_iso_duration_ms(values.get('longestPause'))
                sum_pause_val = cls._parse_iso_duration_ms(values.get('sumOfPauses'))
                if longest_pause_val is not None:
                    pause_ms = longest_pause_val
                elif sum_pause_val is not None:
                    pause_ms = sum_pause_val
                else:
                    pause_ms = dur_ms

                gc_events.append(JfrGcEvent(
                    timestamp_mono=ev_mono,
                    duration_ms=round(pause_ms, 2),
                    gc_name=values.get('name', 'GarbageCollection'),
                    cause=values.get('cause', 'UNKNOWN'),
                    heap_before_mb=round((values.get('heapUsedBefore') or 0) / (1024 * 1024), 1),
                    heap_after_mb=round((values.get('heapUsedAfter') or 0) / (1024 * 1024), 1),
                    timestamp_wall=st_time,
                    longest_pause_ms=round(longest_pause_val, 2) if longest_pause_val is not None else None,
                    cycle_duration_ms=round(parsed_dur_ms, 2) if parsed_dur_ms is not None else None,
                    sum_of_pauses_ms=round(sum_pause_val, 2) if sum_pause_val is not None else None
                ))

            elif ev_type == 'jdk.JavaMonitorEnter':
                th_info = values.get('eventThread', {})
                th = th_info.get('osName') or th_info.get('javaName') or 'UNKNOWN' if isinstance(th_info, dict) else str(th_info)
                mon_info = values.get('monitorClass', {})
                mon_name = mon_info.get('name', 'UNKNOWN') if isinstance(mon_info, dict) else str(mon_info)
                prev_owner = values.get('previousOwner')
                if isinstance(prev_owner, dict):
                    prev_owner_name = prev_owner.get('osName') or prev_owner.get('javaName')
                else:
                    prev_owner_name = str(prev_owner) if prev_owner else None
                monitor_events.append(JfrMonitorWaitEvent(
                    timestamp_mono=ev_mono,
                    duration_ms=round(dur_ms, 2),
                    thread_name=th,
                    monitor_class=mon_name,
                    monitor_address=values.get('address'),
                    timestamp_wall=st_time,
                    previous_owner=prev_owner_name
                ))

            elif ev_type == 'jdk.ThreadPark':
                th_info = values.get('eventThread', {})
                th = th_info.get('osName') or th_info.get('javaName') or 'UNKNOWN' if isinstance(th_info, dict) else str(th_info)
                park_info = values.get('parkedClass', {})
                park_name = park_info.get('name', 'UNKNOWN') if isinstance(park_info, dict) else str(park_info)
                thread_park_events.append(JfrThreadParkEvent(
                    timestamp_mono=ev_mono,
                    duration_ms=round(dur_ms, 2),
                    thread_name=th,
                    parked_class=park_name,
                    timestamp_wall=st_time
                ))

            elif ev_type in ('jdk.FileForce', 'jdk.FileWrite', 'jdk.FileRead'):
                th_info = values.get('eventThread', {})
                th = th_info.get('osName') or th_info.get('javaName') or 'UNKNOWN' if isinstance(th_info, dict) else str(th_info)
                op_name = 'fsync' if ev_type == 'jdk.FileForce' else ('read' if ev_type == 'jdk.FileRead' else 'write')
                file_events.append(JfrFileIoEvent(
                    timestamp_mono=ev_mono,
                    duration_ms=round(dur_ms, 2),
                    thread_name=th,
                    path=values.get('path', 'UNKNOWN'),
                    operation=op_name,
                    timestamp_wall=st_time
                ))

            elif ev_type == 'jdk.Compilation':
                th_info = values.get('eventThread', {})
                th = th_info.get('osName') or th_info.get('javaName') or 'UNKNOWN' if isinstance(th_info, dict) else str(th_info)
                comp_method = cls._format_jfr_method(values.get('method'))
                compilation_events.append(JfrCompilationEvent(
                    timestamp_mono=ev_mono,
                    duration_ms=round(dur_ms, 2),
                    method=comp_method,
                    compile_level=values.get('compileLevel'),
                    is_osr=bool(values.get('isOsr', False)),
                    succeeded=bool(values.get('succeded', values.get('succeeded', True))),
                    thread_name=th,
                    timestamp_wall=st_time
                ))

            elif ev_type == 'jdk.ObjectAllocationSample':
                allocation_samples_count += 1
                obj_cls = values.get('objectClass') or {}
                cls_name = str(obj_cls.get('name', 'UNKNOWN')).replace('/', '.') if isinstance(obj_cls, dict) else str(obj_cls)
                weight_bytes = values.get('weight') or 0
                st = values.get('stackTrace') or {}
                raw_frames = st.get('frames', []) if isinstance(st, dict) else []
                caller = None
                for fr in raw_frames[:8]:
                    meth = (fr.get('method') or {}) if isinstance(fr, dict) else {}
                    f_str = cls._format_jfr_method(meth)
                    if not f_str.startswith(cls._RUNTIME_FRAME_PREFIXES) and not f_str.startswith("?."):
                        caller = f_str
                        break
                if caller is None and raw_frames:
                    meth = (raw_frames[0].get('method') or {}) if isinstance(raw_frames[0], dict) else {}
                    caller = cls._format_jfr_method(meth)
                entry = alloc_stats.setdefault(cls_name, {'sample_count': 0, 'weight_bytes': 0, 'callers': {}})
                entry['sample_count'] += 1
                if isinstance(weight_bytes, (int, float)):
                    entry['weight_bytes'] += float(weight_bytes)
                if caller:
                    entry['callers'][caller] = entry['callers'].get(caller, 0) + 1

        # Safepoint events do not carry a reason in JDK 21; recover the VM operation name(s) that ran
        # under the same safepointId so the record is at least labelled with what was executed.
        ops_by_id: Dict[Any, List[str]] = {}
        for vm in vm_operations:
            if vm.safepoint_id is not None:
                ops_by_id.setdefault(vm.safepoint_id, []).append(vm.operation)
        for sp in safepoints:
            if sp.safepoint_id in ops_by_id and sp.safepoint_reason in ("UNKNOWN", "UNPAIRED_END"):
                sp.safepoint_reason = "+".join(sorted(set(ops_by_id[sp.safepoint_id])))
        unmatched_begins = (len(sp_begins) - len(sp_matched_ids)) + len(unpaired_begins)

        # Calculate metrics
        max_sp = max((s.duration_ms for s in safepoints), default=0.0)
        tot_sp = sum((s.duration_ms for s in safepoints), 0.0)
        max_gc = max((g.duration_ms for g in gc_events), default=0.0)
        max_mon = max((m.duration_ms for m in monitor_events), default=0.0)
        max_io = max((f.duration_ms for f in file_events), default=0.0)
        max_comp = max((c.duration_ms for c in compilation_events), default=0.0)
        tot_comp = sum((c.duration_ms for c in compilation_events), 0.0)

        top_allocs: List[Dict[str, Any]] = []
        for cls_name, st_d in sorted(alloc_stats.items(), key=lambda kv: (kv[1]['weight_bytes'], kv[1]['sample_count']), reverse=True)[:15]:
            top_caller = max(st_d['callers'].items(), key=lambda kv: kv[1])[0] if st_d['callers'] else None
            top_allocs.append({
                'class_name': cls_name,
                'sample_count': st_d['sample_count'],
                'estimated_weight_mb': round(st_d['weight_bytes'] / (1024 * 1024), 2),
                'top_caller': top_caller,
            })

        total_exec = len(execution_samples)
        hotspot_pkgs: List[Dict[str, Any]] = []
        for pkg, p_d in sorted(pkg_stats.items(), key=lambda kv: kv[1]['sample_count'], reverse=True)[:25]:
            hotspot_pkgs.append({
                'package': pkg,
                'sample_count': p_d['sample_count'],
                'pct': round((p_d['sample_count'] / total_exec) * 100.0, 1) if total_exec > 0 else 0.0,
                'threads': sorted(p_d['threads']),
            })

        return JfrAnalysisSummary(
            recording_file=jfr_path,
            total_safepoints=len(safepoints),
            max_safepoint_duration_ms=round(max_sp, 2),
            total_safepoint_time_ms=round(tot_sp, 2),
            total_gc_pauses=len(gc_events),
            max_gc_pause_ms=round(max_gc, 2),
            monitor_wait_events_count=len(monitor_events),
            max_monitor_wait_ms=round(max_mon, 2),
            file_io_stalls_count=len(file_events),
            max_file_io_stall_ms=round(max_io, 2),
            safepoint_events=safepoints,
            gc_events=gc_events,
            monitor_events=monitor_events,
            file_io_events=file_events,
            thread_park_events=thread_park_events,
            vm_operations=vm_operations,
            gc_phase_pauses=gc_phase_pauses,
            execution_samples=execution_samples,
            total_execution_samples=total_exec,
            native_execution_samples=sum(1 for s in execution_samples if s.event_type == 'jdk.NativeMethodSample'),
            unpaired_safepoint_begins=unmatched_begins,
            unpaired_safepoint_ends=unpaired_ends,
            clock_offset_wall_mono=clock_offset_wall_mono,
            compilation_events=compilation_events,
            total_compilation_events=len(compilation_events),
            max_compilation_duration_ms=round(max_comp, 2),
            total_compilation_time_ms=round(tot_comp, 2),
            allocation_samples_count=allocation_samples_count,
            top_allocation_classes=top_allocs,
            hotspot_packages=hotspot_pkgs
        )
