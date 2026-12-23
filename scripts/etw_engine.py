"""
Valinor Diagnostics - Lightweight ETW GPU & Scheduler Engine
Captures targeted Windows ETW events (CSwitch, ReadyThread, SampledProfile, ImageLoad,
and Microsoft-Windows-DxgKrnl 0x277) via a custom minimal WPR profile (.wprp) and
post-processes them offline with xperf.exe to attribute OS preemption, off-CPU waits,
and native OpenGL driver (e.g. nvoglv64.dll) stalls without full GPUView bloat.
"""

from __future__ import annotations

import collections
import csv
import ctypes
import io
import json
import os
import re
import shutil
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
_BELOW_NORMAL_PRIORITY_CLASS = 0x00004000 if os.name == "nt" else 0
_WPR_INSTANCE_NAME = "ValinorLightGPU"

# Minimal WPR profile: in-memory ring buffer (zero continuous ETL disk I/O during gameplay)
# without 1 kHz SampledProfile stack walking. Keeps CSwitch/ReadyThread/Loader + DxgKrnl (0x277).
_VALINOR_WPRP_XML = """<?xml version="1.0" encoding="utf-8"?>
<WindowsPerformanceRecorder Version="1.0" Author="Valinor Diagnostics" Team="Valinor" Comments="Ultra-lightweight in-memory CPU scheduler + DxgKrnl trace">
  <Profiles>
    <SystemCollector Id="ValinorSystemCollector" Name="ValinorETWSystemCollector">
      <BufferSize Value="512" />
      <Buffers Value="16" />
    </SystemCollector>
    <EventCollector Id="ValinorEventCollector" Name="ValinorETWEventCollector">
      <BufferSize Value="512" />
      <Buffers Value="16" />
    </EventCollector>

    <SystemProvider Id="ValinorSystemProvider">
      <Keywords>
        <Keyword Value="CSwitch" />
        <Keyword Value="ReadyThread" />
        <Keyword Value="Loader" />
        <Keyword Value="ProcessThread" />
      </Keywords>
    </SystemProvider>

    <EventProvider Id="ValinorDxgKrnlProvider" Name="Microsoft-Windows-DxgKrnl" Level="5">
      <Keywords>
        <Keyword Value="0x277" />
      </Keywords>
    </EventProvider>

    <Profile Id="ValinorLight.Verbose.Memory" Name="ValinorLight" Description="Lightweight In-Memory ETW Scheduler and DxgKrnl Trace" LoggingMode="Memory" DetailLevel="Verbose">
      <Collectors>
        <SystemCollectorId Value="ValinorSystemCollector">
          <SystemProviderId Value="ValinorSystemProvider" />
        </SystemCollectorId>
        <EventCollectorId Value="ValinorEventCollector">
          <EventProviders>
            <EventProviderId Value="ValinorDxgKrnlProvider" />
          </EventProviders>
        </EventCollectorId>
      </Collectors>
    </Profile>
  </Profiles>
</WindowsPerformanceRecorder>
"""


def _find_wpr_exe() -> Optional[str]:
    if os.name != "nt":
        return None
    for cand in (
        r"C:\Windows\System32\wpr.exe",
        r"C:\Program Files (x86)\Windows Kits\10\Windows Performance Toolkit\wpr.exe",
        shutil.which("wpr"),
    ):
        if cand and os.path.isfile(cand):
            return cand
    return None


def _find_xperf_exe() -> Optional[str]:
    if os.name != "nt":
        return None
    for cand in (
        r"C:\Program Files (x86)\Windows Kits\10\Windows Performance Toolkit\xperf.exe",
        shutil.which("xperf"),
    ):
        if cand and os.path.isfile(cand):
            return cand
    return None


def _is_admin() -> bool:
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def is_etw_supported() -> Tuple[bool, str]:
    """Return (supported, reason) for lightweight WPR/xperf ETW capture."""
    if os.name != "nt":
        return False, "ETW is Windows-only."
    if not _is_admin():
        return False, "ETW requires Administrator privileges (launch Valinor elevated)."
    wpr = _find_wpr_exe()
    if not wpr:
        return False, "wpr.exe not found on this Windows system."
    xperf = _find_xperf_exe()
    if not xperf:
        return False, "xperf.exe (Windows Performance Toolkit) not found."
    return True, "Ready"


def parse_xperf_profile_text(text: str, target_pid: int) -> Dict[str, Any]:
    """
    Parse `xperf -a profile` or `SampledProfile` lines for target_pid module breakdown.
    Returns module sample counts and percentages (e.g., nvoglv64.dll, jvm.dll).
    """
    modules: collections.Counter = collections.Counter()
    total_samples = 0
    pid_token = f"({target_pid})"
    in_target_block = False

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        # xperf -a profile / dumper lines often include `javaw.exe (15800)` or `PID, ...`
        if "SampledProfile" in line and pid_token in line:
            parts = [p.strip() for p in line.split(",")]
            mod = None
            for p in parts:
                if pid_token in p:
                    continue
                if ".dll" in p.lower() or ".exe" in p.lower() or ".sys" in p.lower():
                    mod = os.path.basename(p.split("!")[0].strip())
                    break
            if not mod and len(parts) >= 4:
                mod = parts[-1] or "unknown"
            if mod:
                modules[mod] += 1
                total_samples += 1
            continue

        # Summary table format from `xperf -a profile`: Process / Module / Count
        if pid_token in line:
            in_target_block = True
        elif in_target_block and re.match(r"^[A-Za-z0-9_.\-]+\.exe\s*\(\d+\)", line):
            in_target_block = False

        if in_target_block or pid_token in line:
            m_mod = re.search(r"([A-Za-z0-9_.\-]+\.(?:dll|exe|sys))", line, re.IGNORECASE)
            m_cnt = re.search(r",\s*(\d+)\s*(?:,|$)", line)
            if m_mod and m_cnt:
                mod_name = os.path.basename(m_mod.group(1))
                cnt = int(m_cnt.group(1))
                if cnt > 0:
                    modules[mod_name] += cnt
                    total_samples += cnt

    top_mods = [
        {
            "module": mod,
            "samples": cnt,
            "pct": round((cnt / total_samples) * 100.0, 1) if total_samples > 0 else 0.0,
        }
        for mod, cnt in modules.most_common(10)
    ]
    driver_pct = sum(
        m["pct"] for m in top_mods
        if any(k in m["module"].lower() for k in ("nvoglv", "atio", "amdo", "igx", "ig75", "opengl32", "dxg"))
    )
    return {
        "total_profile_samples": total_samples,
        "top_modules": top_mods,
        "native_driver_pct": round(driver_pct, 1),
    }


def parse_xperf_cswitch_and_ready_text(
    cswitch_text: str,
    ready_text: str,
    target_pid: int,
    etw_start_mono_s: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Parse `xperf -a cswitch` / `dumper` CSwitch & ReadyThread stats for target_pid.
    Extracts off-CPU wait durations, CPU scheduler ready-to-run delays, and timestamped
    significant stall events (for per-hitch temporal correlation).
    """
    pid_token = f"({target_pid})"
    wait_durations_ms: List[float] = []
    ready_delays_ms: List[float] = []
    significant_waits: List[Dict[str, Any]] = []
    significant_preemptions: List[Dict[str, Any]] = []
    max_wait_ms = 0.0
    max_ready_ms = 0.0
    cswitch_count = 0

    def _extract_ts_us(parts: List[str]) -> Optional[float]:
        # Standard xperf line: EventType, TimeStamp(us), Process (PID), TID, ...
        if len(parts) >= 2 and re.fullmatch(r"\d+(?:\.\d+)?", parts[1]):
            try:
                return float(parts[1])
            except ValueError:
                return None
        return None

    for raw in cswitch_text.splitlines():
        line = raw.strip()
        if not line or pid_token not in line:
            continue
        if "CSwitch" in line or "Wait" in line or "," in line:
            cswitch_count += 1
            parts = [p.strip() for p in line.split(",")]
            ts_us = _extract_ts_us(parts)
            nums = [p for p in parts if re.fullmatch(r"\d+(?:\.\d+)?", p)]
            for n_str in reversed(nums[-3:]):
                try:
                    val = float(n_str)
                except ValueError:
                    continue
                if 100.0 <= val <= 5_000_000.0:
                    ms = val / 1000.0
                    wait_durations_ms.append(ms)
                    if ms > max_wait_ms:
                        max_wait_ms = ms
                    if ms >= 15.0:
                        ev: Dict[str, Any] = {"duration_ms": round(ms, 2)}
                        if ts_us is not None:
                            ev["offset_s"] = round(ts_us / 1_000_000.0, 4)
                            if etw_start_mono_s is not None:
                                ev["ts_mono_s"] = round(etw_start_mono_s + (ts_us / 1_000_000.0), 4)
                        significant_waits.append(ev)
                    break

    for raw in ready_text.splitlines():
        line = raw.strip()
        if not line or pid_token not in line:
            continue
        if "ReadyThread" in line or "," in line:
            parts = [p.strip() for p in line.split(",")]
            ts_us = _extract_ts_us(parts)
            nums = [p for p in parts if re.fullmatch(r"\d+(?:\.\d+)?", p)]
            for n_str in reversed(nums[-3:]):
                try:
                    val = float(n_str)
                except ValueError:
                    continue
                if 50.0 <= val <= 2_000_000.0:
                    ms = val / 1000.0
                    ready_delays_ms.append(ms)
                    if ms > max_ready_ms:
                        max_ready_ms = ms
                    if ms >= 10.0:
                        ev = {"duration_ms": round(ms, 2)}
                        if ts_us is not None:
                            ev["offset_s"] = round(ts_us / 1_000_000.0, 4)
                            if etw_start_mono_s is not None:
                                ev["ts_mono_s"] = round(etw_start_mono_s + (ts_us / 1_000_000.0), 4)
                        significant_preemptions.append(ev)
                    break

    significant_waits.sort(key=lambda e: -e["duration_ms"])
    significant_preemptions.sort(key=lambda e: -e["duration_ms"])

    return {
        "cswitch_events": cswitch_count,
        "long_waits_over_20ms": sum(1 for w in wait_durations_ms if w >= 20.0),
        "long_waits_over_100ms": sum(1 for w in wait_durations_ms if w >= 100.0),
        "max_off_cpu_wait_ms": round(max_wait_ms, 2),
        "total_sampled_wait_ms": round(sum(wait_durations_ms), 2),
        "ready_events": len(ready_delays_ms),
        "max_ready_delay_ms": round(max_ready_ms, 2),
        "preemptions_over_15ms": sum(1 for r in ready_delays_ms if r >= 15.0),
        "significant_waits": significant_waits[:64],
        "significant_preemptions": significant_preemptions[:64],
    }


def parse_dxgkrnl_summary(dumper_text: str) -> Dict[str, Any]:
    """Summarize Microsoft-Windows-DxgKrnl Present/Flip/Submit/VSync events from xperf dumper."""
    flip_count = 0
    vsync_count = 0
    queue_submit_count = 0
    for raw in dumper_text.splitlines():
        if "DxgKrnl" not in raw:
            continue
        low = raw.lower()
        if "flip" in low or "present" in low:
            flip_count += 1
        elif "vsync" in low:
            vsync_count += 1
        elif "submit" in low or "queue" in low:
            queue_submit_count += 1
    return {
        "dxgkrnl_flip_present_events": flip_count,
        "dxgkrnl_vsync_events": vsync_count,
        "dxgkrnl_queue_submit_events": queue_submit_count,
    }


class EtwTraceSession:
    """Manages one lightweight WPR ETW capture tied to a Valinor session directory."""

    def __init__(self):
        self.active: bool = False
        self.session_dir: Optional[str] = None
        self.wprp_path: Optional[str] = None
        self.etl_path: Optional[str] = None
        self.target_pid: Optional[int] = None
        self.start_time: Optional[float] = None
        self.last_error: Optional[str] = None

    def start(self, session_dir: str, target_pid: int) -> bool:
        ok, reason = is_etw_supported()
        if not ok:
            self.last_error = reason
            return False

        wpr = _find_wpr_exe()
        if not wpr:
            self.last_error = "wpr.exe unavailable"
            return False

        os.makedirs(session_dir, exist_ok=True)
        self.session_dir = session_dir
        self.target_pid = target_pid
        self.wprp_path = os.path.join(session_dir, "valinor_light_gpu.wprp")
        self.etl_path = os.path.join(session_dir, "valinor_etw.etl")

        with open(self.wprp_path, "w", encoding="utf-8") as f:
            f.write(_VALINOR_WPRP_XML)

        flags = _CREATE_NO_WINDOW | _BELOW_NORMAL_PRIORITY_CLASS
        start_cmd = [wpr, "-start", f"{self.wprp_path}!ValinorLight", "-instancename", _WPR_INSTANCE_NAME]
        try:
            proc = subprocess.run(
                start_cmd,
                capture_output=True, text=True, timeout=15, creationflags=flags,
            )
            if proc.returncode != 0:
                # Only spend time cancelling a stale session if start collided with an active instance
                subprocess.run(
                    [wpr, "-cancel", "-instancename", _WPR_INSTANCE_NAME],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=5, creationflags=flags,
                )
                proc = subprocess.run(
                    start_cmd,
                    capture_output=True, text=True, timeout=15, creationflags=flags,
                )
            if proc.returncode != 0:
                err_msg = (proc.stderr or proc.stdout or "").strip()
                self.last_error = f"wpr -start failed (rc={proc.returncode}): {err_msg[:220]}"
                self.active = False
                return False
            self.active = True
            self.start_time = time.monotonic()
            self.last_error = None
            return True
        except Exception as e:
            self.last_error = f"wpr -start exception: {e}"
            self.active = False
            return False

    def stop_and_analyze(self, keep_etl: bool = False) -> Dict[str, Any]:
        """Stop WPR ETW recording, parse ETL via xperf offline, and write etw_analysis_summary.json."""
        if not self.active or not self.session_dir or not self.etl_path:
            return {
                "etw_status": "NOT_STARTED",
                "error": self.last_error or "ETW session was not active.",
            }

        self.active = False
        wpr = _find_wpr_exe()
        xperf = _find_xperf_exe()
        flags = _CREATE_NO_WINDOW | _BELOW_NORMAL_PRIORITY_CLASS

        if not wpr:
            return {"etw_status": "FAILED", "error": "wpr.exe unavailable at stop."}

        try:
            stop_proc = subprocess.run(
                [wpr, "-stop", self.etl_path, "-instancename", _WPR_INSTANCE_NAME],
                capture_output=True, text=True, timeout=45, creationflags=flags,
            )
            if stop_proc.returncode != 0 or not os.path.isfile(self.etl_path):
                err_msg = (stop_proc.stderr or stop_proc.stdout or "").strip()
                res = {"etw_status": "STOP_FAILED", "error": err_msg[:240]}
                self._write_summary(res)
                return res
        except Exception as e:
            res = {"etw_status": "STOP_EXCEPTION", "error": str(e)}
            self._write_summary(res)
            return res

        etl_size_mb = round(os.path.getsize(self.etl_path) / (1024 * 1024), 2)
        profile_enabled = "SampledProfile" in _VALINOR_WPRP_XML
        summary: Dict[str, Any] = {
            "etw_status": "RECORDED",
            "target_pid": self.target_pid,
            "etl_size_mb": etl_size_mb,
            "etl_kept": bool(keep_etl),
            "etw_start_mono_s": round(self.start_time, 6) if self.start_time is not None else None,
            "sampled_profile_enabled": profile_enabled,
            "profile_modules": {},
            "scheduler_stats": {},
            "dxgkrnl_stats": {},
        }

        if xperf and self.target_pid:
            # Single-pass xperf decode with -ao per action; skip -a profile when SampledProfile is disabled
            prof_p = os.path.join(self.session_dir, "_etw_prof.txt")
            cs_p = os.path.join(self.session_dir, "_etw_cs.txt")
            rt_p = os.path.join(self.session_dir, "_etw_rt.txt")
            dx_p = os.path.join(self.session_dir, "_etw_dx.txt")
            try:
                xp_cmd = [xperf, "-i", self.etl_path, "-tle", "-tti", "-target", "machine"]
                if profile_enabled:
                    xp_cmd.extend(["-a", "profile", "-detail", "-ao", prof_p])
                xp_cmd.extend([
                    "-a", "cswitch", "-thread", "-ao", cs_p,
                    "-a", "readythread", "-ao", rt_p,
                ])
                xp = subprocess.run(
                    xp_cmd,
                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                    timeout=90, creationflags=flags,
                )
                if xp.returncode != 0:
                    summary["xperf_rc"] = xp.returncode
                    summary["xperf_error"] = (xp.stderr or "").strip()[:300]
                if profile_enabled and os.path.isfile(prof_p):
                    with open(prof_p, "r", encoding="utf-8", errors="replace") as f:
                        summary["profile_modules"] = parse_xperf_profile_text(f.read(), self.target_pid)
                if os.path.isfile(cs_p) or os.path.isfile(rt_p):
                    cs_txt = open(cs_p, "r", encoding="utf-8", errors="replace").read() if os.path.isfile(cs_p) else ""
                    rt_txt = open(rt_p, "r", encoding="utf-8", errors="replace").read() if os.path.isfile(rt_p) else ""
                    summary["scheduler_stats"] = parse_xperf_cswitch_and_ready_text(
                        cs_txt, rt_txt, self.target_pid, etw_start_mono_s=self.start_time
                    )

                # Separate DxgKrnl dump with braced GUID so any provider-filter quirk never blocks profile/cswitch
                dx_p_res = subprocess.run(
                    [
                        xperf, "-i", self.etl_path, "-tle", "-tti",
                        "-a", "dumper", "-provider", "{802EC45A-1E99-4B83-9920-87C98277BA9D}", "-ao", dx_p,
                    ],
                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                    timeout=60, creationflags=flags,
                )
                if dx_p_res.returncode == 0 and os.path.isfile(dx_p):
                    with open(dx_p, "r", encoding="utf-8", errors="replace") as f:
                        summary["dxgkrnl_stats"] = parse_dxgkrnl_summary(f.read())
            except Exception as e:
                summary["xperf_error"] = str(e)
            finally:
                for tmp_p in (prof_p, cs_p, rt_p, dx_p):
                    try:
                        if os.path.isfile(tmp_p):
                            os.remove(tmp_p)
                    except Exception:
                        pass

        self._write_summary(summary)

        if not keep_etl:
            try:
                os.remove(self.etl_path)
            except Exception:
                pass

        return summary

    def _write_summary(self, data: Dict[str, Any]):
        if not self.session_dir:
            return
        out_path = os.path.join(self.session_dir, "etw_analysis_summary.json")
        try:
            with open(out_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except Exception:
            pass
