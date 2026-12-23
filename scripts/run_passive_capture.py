"""
Valinor Diagnostics - Passive Capture Runner (Redesigned for Non-Invasive Diagnostics)

Guarantees:
1. Observer-Free Default: Synchronous jcmd Thread.print triggers are DISABLED by default during active gameplay
   to avoid inducing artificial 1-second VM safepoint stalls.
2. Optional Asynchronous JFR: Uses AsynchronousJfrController to record flight recordings in the background
   with zero thread pauses.
3. Explicit Provenance & Observer Effect Reporting: Captures full metadata on whether diagnostic tooling was active.
"""

import os
import sys

# Ensure repository root is in sys.path
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import time
import json
import argparse
import datetime
from scripts.telemetry_engine import (
    TelemetryCollector,
    PresentMonDiscovery,
    ProcessDetector,
    ShaderDiscoveryEngine,
    InstanceConfigInspector,
    get_primary_display_info,
)
from scripts.asynchronous_jfr_engine import AsynchronousJfrController, JfrEventParser, JfrProfileMode


def run_passive_capture(target_pid: int,
                        duration_seconds: int = 300,
                        output_base: str = "raw_telemetry",
                        enable_jfr: bool = True,
                        enable_invasive_jcmd: bool = False,
                        jfr_profile: str = "lightweight"):
    print(f"[Capture Runner] Starting non-invasive passive capture on PID {target_pid} for {duration_seconds}s...")
    
    # Pre-check PresentMon
    pm_disc = PresentMonDiscovery.find_executable()
    print(f"[Capture Runner] PresentMon Provider: {pm_disc.get('version')} ({pm_disc.get('path')})")
    
    wall_anchor = time.time()
    mono_anchor = time.monotonic()

    # Best-effort read-only client config snapshot using target PID discovery
    client_cfg: dict = {}
    proc_info: dict = {}
    mc_dir = None
    try:
        proc_info = ProcessDetector.get_process_instance_info(target_pid) or {}
    except Exception:
        proc_info = {}
    try:
        mc_dir = proc_info.get('minecraft_dir') or ProcessDetector.get_valinor_minecraft_dir()
        inst_cfg = {}
        if mc_dir:
            sh = ShaderDiscoveryEngine.discover_shaders(mc_dir)
            inst_cfg = InstanceConfigInspector.inspect(mc_dir)
            client_cfg = {
                'shaders': sh.get('active_shaderpack'),
                'shader_count': sh.get('shaderpacks_count', 0),
                'shader_loader': sh.get('shader_loader'),
                'active_shader_config': sh.get('active_shader_config', {}),
                'game_options': inst_cfg.get('game_options', {}),
                'mod_configs': inst_cfg.get('mod_configs', {}),
                'minecraft_dir': mc_dir,
            }
        resolution = (
            inst_cfg.get('resolution')
            or proc_info.get('launch_resolution')
            or get_primary_display_info().get('resolution')
        )
        if resolution:
            client_cfg['resolution'] = resolution
    except Exception:
        client_cfg = {}

    instance_name = (
        proc_info.get('classification')
        or ('Valinor' if (mc_dir and 'Valinor' in mc_dir) else 'Minecraft Client')
    )
    mc_version = proc_info.get('minecraft_version') or 'UNKNOWN'

    meta = {
        'instance_name': instance_name,
        'target_pid': target_pid,
        'mode': 'Passive_Investigation_Capture',
        'planned_duration_seconds': duration_seconds,
        'minecraft_version': mc_version,
        'loader': proc_info.get('loader') or 'unknown',
        'start_timestamp_wall': datetime.datetime.now().isoformat(),
        **client_cfg,
        'clock_synchronization': {
            'start_timestamp_wall': datetime.datetime.now().isoformat(),
            'start_wall_epoch': wall_anchor,
            'start_mono': mono_anchor,
            'offset_wall_mono': wall_anchor - mono_anchor
        },
        'diagnostic_modes': {
            'asynchronous_jfr_enabled': enable_jfr,
            'synchronous_jcmd_enabled': enable_invasive_jcmd,
            'safepoint_observer_protection': not enable_invasive_jcmd
        }
    }
    
    collector = TelemetryCollector(target_pid, output_base)
    session_dir = None
    saved_session = None
    jfr_ctrl = None
    jfr_status = {
        'requested': bool(enable_jfr),
        'profile': None,
        'available': None,
        'started': False,
        'start_error': None,
        'stopped': None,
        'stop_error': None,
        'file_present': None,
        'file_size_bytes': 0,
        'file_nonempty': False,
        'parsed': None,
        'requested_settings': [],
    }

    try:
        session_dir = collector.start_capture("Passive_Investigation_Capture", meta)
        print(f"[Capture Runner] Session directory created: {session_dir}")

        # Initialize asynchronous JFR if requested. Every outcome is persisted to jfr_status.json so a
        # later analysis can tell "JFR was never requested" from "JFR was requested but failed".
        if enable_jfr:
            prof_mode = JfrProfileMode.THREAD_EXECUTION if jfr_profile == "thread-execution" else JfrProfileMode.LIGHTWEIGHT
            jfr_status['profile'] = prof_mode.value
            jfr_ctrl = AsynchronousJfrController(
                target_pid=target_pid,
                output_dir=session_dir,
                recording_name="valinor_flight_recording"
            )
            jfr_status['available'] = jfr_ctrl.is_available()
            if jfr_ctrl.is_available():
                started = jfr_ctrl.start_recording(mode=prof_mode)
                jfr_status['started'] = bool(started)
                jfr_status['requested_settings'] = list(jfr_ctrl.requested_settings)
                if started:
                    print(f"[Capture Runner] Asynchronous JFR started successfully ({prof_mode.value} mode).")
                else:
                    err_detail = f": {jfr_ctrl.last_error}" if getattr(jfr_ctrl, 'last_error', None) else ""
                    jfr_status['start_error'] = jfr_ctrl.last_error or "unknown"
                    print(f"[Capture Runner] Notice: JFR could not attach to target PID (process may not support live attach{err_detail}).")
            else:
                jfr_status['start_error'] = "Adoptium jcmd/jfr binaries not found"
                print("[Capture Runner] Notice: Adoptium JFR binary not found; proceeding with external telemetry.")

            collector.jfr_status = dict(jfr_status)
            collector.session_meta['jfr_status'] = dict(jfr_status)
            try:
                with open(os.path.join(session_dir, "jfr_status.json"), 'w', encoding='utf-8') as f:
                    json.dump(jfr_status, f, indent=2)
            except Exception as e:
                print(f"[Capture Runner] Warning: could not write initial jfr_status.json: {e}")

        start_t = time.monotonic()
        last_print = start_t

        while True:
            now = time.monotonic()
            elapsed = now - start_t
            if elapsed >= duration_seconds:
                break

            fw = getattr(collector, 'frame_worker', None)
            if now - last_print >= 15.0:
                last_print = now
                frames = 0
                if fw and hasattr(fw, 'stats'):
                    frames = fw.stats.get('valid_frame_events', 0)
                print(f"[Capture Runner] Progress: {int(elapsed)}s / {duration_seconds}s ({elapsed/duration_seconds*100:.1f}%) | Frames: {frames} | 1Hz samples: {collector.sample_count}")

            time.sleep(0.5)
    except KeyboardInterrupt:
        print("[Capture Runner] Interrupted by user early.")
    finally:
        print("[Capture Runner] Stopping telemetry capture and flushing buffers...")
        if jfr_ctrl and session_dir:
            if jfr_ctrl.is_recording:
                print("[Capture Runner] Stopping asynchronous JFR and flushing flight recording to disk...")
                jfr_status['stopped'] = bool(jfr_ctrl.stop_recording())
                if not jfr_status['stopped']:
                    jfr_status['stop_error'] = jfr_ctrl.last_error or "unknown"
            elif jfr_status.get('started'):
                jfr_status['stopped'] = False

            jfr_file = getattr(jfr_ctrl, 'jfr_filename', '')
            file_present = os.path.isfile(jfr_file) if jfr_file else False
            file_size = os.path.getsize(jfr_file) if file_present else 0
            file_nonempty = bool(file_present and file_size > 0)
            jfr_status['file_present'] = bool(file_present)
            jfr_status['file_size_bytes'] = file_size
            jfr_status['file_nonempty'] = bool(file_nonempty)

            if file_nonempty:
                clock_offset = (jfr_ctrl.start_wall - jfr_ctrl.start_mono) if (jfr_ctrl.start_wall and jfr_ctrl.start_mono) else (wall_anchor - mono_anchor)
                summary = JfrEventParser.parse_jfr_file(jfr_file, clock_offset_wall_mono=clock_offset)
                jfr_status['parsed'] = summary is not None
                if summary:
                    summary.requested_settings = list(jfr_ctrl.requested_settings)
                    summary.profile_mode = jfr_ctrl.profile_mode
                    summary_path = os.path.join(session_dir, "jfr_analysis_summary.json")
                    with open(summary_path, 'w', encoding='utf-8') as f:
                        json.dump(summary.to_dict(), f, indent=2)
                    print(f"[Capture Runner] JFR analysis summary written: {summary.total_safepoints} safepoints, {summary.total_gc_pauses} GCs, {len(summary.thread_park_events)} parks, {summary.monitor_wait_events_count} monitor waits, {summary.total_execution_samples} thread samples ({summary.native_execution_samples} native).")
            else:
                jfr_status['parsed'] = False

        if session_dir and enable_jfr:
            try:
                with open(os.path.join(session_dir, "jfr_status.json"), 'w', encoding='utf-8') as f:
                    json.dump(jfr_status, f, indent=2)
            except Exception as e:
                print(f"[Capture Runner] Warning: could not write jfr_status.json: {e}")

        if session_dir:
            collector.jfr_status = dict(jfr_status)
            collector.session_meta['jfr_status'] = dict(jfr_status)
            saved_session = collector.stop_capture()
        collector.stop()
        print(f"[Capture Runner] Capture complete! Session flushed to: {saved_session}")
        
    return saved_session


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="Valinor Diagnostics Non-Invasive Capture Runner")
    parser.add_argument("--pid", type=int, required=True, help="Target Minecraft PID")
    parser.add_argument("--duration", type=int, default=300, help="Duration in seconds (default 300)")
    parser.add_argument("--output", type=str, default="raw_telemetry", help="Base output directory")
    parser.add_argument("--no-jfr", action="store_true", help="Disable asynchronous JFR")
    parser.add_argument("--profile", "--jfr-profile", dest="profile", choices=["lightweight", "thread-execution"], default="lightweight", help="JFR profile mode (default: lightweight)")
    parser.add_argument("--allow-invasive-jcmd", action="store_true", help="Enable invasive jcmd safepoint dumps (WARNING: induces 1s freezes)")
    args = parser.parse_args()
    
    run_passive_capture(
        target_pid=args.pid,
        duration_seconds=args.duration,
        output_base=args.output,
        enable_jfr=not args.no_jfr,
        enable_invasive_jcmd=args.allow_invasive_jcmd,
        jfr_profile=args.profile
    )
