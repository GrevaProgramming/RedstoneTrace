"""
Valinor Diagnostics - concise, decision-oriented summary for investigation reports.

The full investigation text is very detailed (every table, finding and stack). This module turns the
same data into a short top-of-report summary that answers, in order:

  1. What is the verdict and what is limiting FPS (GPU vs CPU vs waiting)?
  2. Where does each frame go - and what is *inside* each broad phase (mods / methods / HUD layers)?
  3. Is the render thread working or waiting (GPU fence, frame limiter, window events, swap)?
  4. What caused the stalls (>= 100 ms), grouped by cause rather than listed one by one?
  5. What should I actually do (deduplicated, max 5 items)?
  6. What was checked and cleared?

All functions are pure (dict in -> text/dicts out) and tolerant of missing fields so older captures
still render. Nothing here changes any measurement.
"""

import re
from typing import Any, Dict, List, Optional, Tuple

BAR_WIDTH = 12
STALL_MS = 100.0
BOUNDARY_S = 1.5

# Breakdown key -> Spark phase name (ValinorSparkSampler uses ProbeRecorder phase names)
_SPARK_PHASE = {
    "dh": "distant_horizons",
    "tick": "tick",
    "shadow": "shadow",
    "terrain": "terrain",
    "entities": "entities",
    "particles": "particles",
    "composite": "composite",
    "sr_upscale": "sr_upscale",
    "hud": "hud",
    "screen": "screen",
    "render_setup": "render_setup",
    "frame_other": "frame_other",
    "swap": "swap",
    "gui": "gui",
}

# (kind, label, regex over the lower-cased caller chain)
_WAIT_PATTERNS: List[Tuple[str, str, str]] = [
    ("gpu_fence", "Waiting for GPU to finish", r"glclientwaitsync|glfinish|glwaitsync"),
    ("frame_limiter", "Frame cap / pacing sleep (intentional)", r"precisewait|topoffgpuwaitbeforeswap|throttleunfocused|limitdisplayfps|framelimiter"),
    ("window_events", "Waiting on Windows (window/input events)", r"glfwpollevents"),
    ("swap", "Waiting for display / VSync", r"glfwswapbuffers"),
]

_FRIENDLY_GPU_LABELS = {
    "composite": "Shader Post-Processing (Iris)",
    "Iris Composite/Shaders GPU": "Shader Post-Processing (Iris)",
    "(other / untracked)": "Other GPU Work",
}

_FRIENDLY_CPU_LABELS = {
    "render_setup": "Frame Setup / Screen Copy",
    "GameRenderer Setup / Blit": "Frame Setup / Screen Copy",
    "swap": "Display Sync / Flip",
    "SwapBuffers / Flip": "Display Sync / Flip",
    "frame_other": "Background Tasks / Frame Cap",
    "Frame Tasks / Pacing Wait": "Background Tasks / Frame Cap",
    "composite": "Shader Post-Processing",
    "Iris Composite/Shaders": "Shader Post-Processing",
}

_COMPONENT_LABELS = {
    "swap": "Display sync / GPU backlog stall",
    "frame_other": "Main-thread task or frame-cap stall",
    "tick": "Client tick spike",
    "world": "World render spike",
    "hud": "HUD / GUI spike",
    "render_setup": "Frame setup / screen copy spike",
    "mixed": "Mixed freeze (several things spiked together)",
    "window_events": "Windows paused the game window",
}

_HITCH_ADVICE = {
    "window_events": (
        "Not a graphics cost. Windows was busy with the game window (alt-tab / focus change, an overlay such as "
        "Game Bar / Discord / NVIDIA, a device connecting, or clicking/dragging the window). Check whether the "
        "timestamps match something you did."
    ),
    "swap": "GPU/VSync backpressure at display flip: lower shader load or check VSync / frame cap.",
    "frame_other": "Main-thread work outside rendering (task queue, pre-render hooks, frame cap).",
    "tick": "A client tick took unusually long: inspect tick-time mods (see Phase drill-downs above).",
    "world": "Rendering the world itself spiked: chunk/entity/shader load at that moment.",
    "hud": "HUD or GUI drawing spiked.",
    "render_setup": "Screen-space post-processing / screen copy spiked.",
    "mixed": "Several phases spiked together (often a GC pause, disk I/O or an OS hiccup).",
}


def _gpu_label(key: str, raw: Any) -> str:
    s = str(raw or key)
    return _FRIENDLY_GPU_LABELS.get(key) or _FRIENDLY_GPU_LABELS.get(s) or s


def _cpu_label(key: str, raw: Any) -> str:
    s = str(raw or key)
    return _FRIENDLY_CPU_LABELS.get(key) or _FRIENDLY_CPU_LABELS.get(s) or s


def _f(v: Any, default: float = 0.0) -> float:
    try:
        if v is None:
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _clip(text: Any, n: int) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= n else s[: max(0, n - 1)].rstrip() + "…"


def _bar(pct: float, width: int = BAR_WIDTH) -> str:
    n = max(0, min(width, int(round(_f(pct) / 100.0 * width))))
    return "█" * n + "░" * (width - n)


def _short_method(m: Any, n: int = 62) -> str:
    s = str(m or "")
    return s if len(s) <= n else "…" + s[-(n - 1):]


# --------------------------------------------------------------------------------------
# Analysis helpers (pure, unit-tested)
# --------------------------------------------------------------------------------------

def classify_render_thread_time(spark: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Split Spark Render-thread samples into 'waiting' kinds vs 'working' using caller chains."""
    spark = spark or {}
    total = int(spark.get("total_samples") or 0)
    waits: Dict[str, Dict[str, Any]] = {}
    for ch in spark.get("caller_chains") or []:
        if not isinstance(ch, dict):
            continue
        chain = str(ch.get("chain") or "").lower()
        pct = _f(ch.get("total_pct"))
        for kind, label, rx in _WAIT_PATTERNS:
            if re.search(rx, chain):
                slot = waits.setdefault(kind, {"kind": kind, "label": label, "pct": 0.0, "mod": ch.get("mod")})
                slot["pct"] += pct
                break
    waiting = sorted(waits.values(), key=lambda w: -w["pct"])
    waiting_pct = min(100.0, sum(w["pct"] for w in waiting))
    return {
        "samples": total,
        "waiting": waiting,
        "waiting_pct": round(waiting_pct, 1),
        "working_pct": round(max(0.0, 100.0 - waiting_pct), 1) if total else 0.0,
    }


def classify_hitches(probe_sum: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Group the probe's worst frames (>= 100 ms) by dominant cause instead of listing them one by one."""
    probe_sum = probe_sum or {}
    rows = probe_sum.get("worst_frames") or []
    spark = probe_sum.get("spark_profile") or {}
    snaps = [s for s in (spark.get("hitch_snapshots") or []) if isinstance(s, dict)]
    swap_snaps = [s for s in snaps if s.get("phase") == "swap"]
    poll_snaps = [s for s in swap_snaps if "glfwpollevents" in " ".join(s.get("frames") or []).lower()]
    swap_is_poll = bool(swap_snaps) and len(poll_snaps) * 2 >= len(swap_snaps)

    anchor = probe_sum.get("clock_anchor") or {}
    t0 = probe_sum.get("first_ts_mono_s")
    if t0 is None:
        t0 = anchor.get("ts_mono_s")
    t1 = probe_sum.get("last_ts_mono_s")

    groups: Dict[str, Dict[str, Any]] = {}
    boundary: List[Dict[str, Any]] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        rm = _f(r.get("render_ms"))
        if rm < STALL_MS:
            continue
        comps = {
            "swap": _f(r.get("swap_ms")),
            "frame_other": _f(r.get("frame_other_ms")),
            "tick": _f(r.get("tick_ms")),
            "world": _f(r.get("world_ms")),
            "hud": _f(r.get("hud_ms")) + _f(r.get("screen_ms")),
            "render_setup": _f(r.get("render_setup_ms")),
        }
        dom, val = max(comps.items(), key=lambda kv: kv[1])
        kind = dom if val >= 0.5 * rm else "mixed"
        if kind == "swap" and swap_is_poll:
            kind = "window_events"
        ts = r.get("ts_mono_s")
        rel = (_f(ts) - _f(t0)) if (ts is not None and t0 is not None) else None
        is_boundary = False
        if ts is not None:
            if t1 is not None and (_f(t1) - _f(ts)) <= BOUNDARY_S:
                is_boundary = True
            if t0 is not None and (_f(ts) - _f(t0)) <= BOUNDARY_S:
                is_boundary = True
        entry = {"ms": rm, "t": rel, "kind": kind}
        if is_boundary:
            boundary.append(entry)
            continue
        g = groups.setdefault(kind, {"kind": kind, "count": 0, "min": rm, "max": rm, "times": []})
        g["count"] += 1
        g["min"] = min(g["min"], rm)
        g["max"] = max(g["max"], rm)
        if rel is not None:
            g["times"].append(rel)
    ordered = sorted(groups.values(), key=lambda g: (-g["count"], -g["max"]))
    return {"groups": ordered, "boundary": boundary, "frames_considered": len(rows)}


def _suspect_theme(item: Dict[str, Any]) -> str:
    title = str(item.get("suspect") or "").lower()
    if "gpu" in title:
        return "gpu"
    if "blocked on" in title or "window event" in title or "fence" in title:
        return "wait"
    if "tick" in title:
        return "tick"
    if "stop-the-world" in title or "safepoint" in title or "garbage" in title:
        return "jvm"
    if "render phase" in title:
        return "phase:" + title.split("render phase bottleneck:")[-1].strip()[:24]
    return str(item.get("issue_id") or title)


def _is_idle_wait_hotspot(item: Dict[str, Any]) -> bool:
    title = str(item.get("suspect") or "")
    evidence = str(item.get("evidence") or "")
    return "Spark Profiler Hotspot" in title and "`idle` phase" in evidence


# --------------------------------------------------------------------------------------
# Section builders
# --------------------------------------------------------------------------------------

def _drill(spark: Dict[str, Any], breakdown_key: str, indent: str = "      ") -> List[str]:
    phase = _SPARK_PHASE.get(breakdown_key)
    pd = (spark.get("phase_hotspots") or {}).get(phase) if phase else None
    out: List[str] = []
    if isinstance(pd, dict) and int(pd.get("total_samples") or 0) >= 6:
        mod_lim = 4 if breakdown_key == "tick" else 3
        meth_lim = 3 if breakdown_key == "tick" else 2
        mods = [m for m in (pd.get("mods") or []) if isinstance(m, dict) and m.get("mod") != "jdk_runtime"][:mod_lim]
        meths = [m for m in (pd.get("methods") or []) if isinstance(m, dict)][:meth_lim]
        if mods:
            out.append(
                f"{indent}↳ render thread was in: "
                + ", ".join(f"{m.get('mod')} {_f(m.get('pct')):.0f}%" for m in mods)
                + f"  (n={int(pd.get('total_samples') or 0)})"
            )
        if meths:
            out.append(
                f"{indent}↳ hottest: "
                + "; ".join(f"`{_short_method(m.get('method'))}` [{m.get('mod')}] {_f(m.get('pct')):.0f}%" for m in meths)
            )
    if breakdown_key == "tick":
        ts = spark.get("tick_spike_hotspots") or {}
        ts_total = int(ts.get("total_samples") or 0)
        if ts_total > 0:
            t_mods = [m for m in (ts.get("mods") or []) if isinstance(m, dict) and m.get("mod") != "jdk_runtime"][:3]
            t_meths = [m for m in (ts.get("methods") or []) if isinstance(m, dict)][:2]
            bits = []
            if t_mods:
                bits.append(", ".join(f"{m.get('mod')} {_f(m.get('pct')):.0f}%" for m in t_mods))
            if t_meths:
                bits.append("; ".join(f"`{_short_method(m.get('method'))}` [{m.get('mod')}]" for m in t_meths))
            if bits:
                thresh = _f(ts.get("threshold_ms"), 10.0)
                out.append(f"{indent}↳ slow ticks (>={thresh:.0f}ms, n={ts_total}): " + " | ".join(bits))
    return out


def _verdict_lines(r: Any, ps: Optional[Dict[str, Any]]) -> List[str]:
    status = str(getattr(r, "overall_status", "") or "UNKNOWN")
    nice = {
        "SMOOTH_PERFORMANCE": "SMOOTH",
        "CLEAN_PERFORMANCE": "SMOOTH",
        "SEVERE_HITCHING": "HITCHY",
        "NO_FRAME_DATA": "NO FRAME DATA",
    }.get(status, status.replace("_", " "))
    p50 = _f(getattr(r, "p50_ms", 0.0))
    p95 = _f(getattr(r, "p95_ms", 0.0))
    mx = _f(getattr(r, "max_hitch_ms", 0.0))
    clusters = len(getattr(r, "hitch_clusters", None) or [])
    lines = ["## Verdict"]
    head = f"{nice}"
    if p50 > 0:
        rough = f", drops to ~{1000.0 / p95:.0f} FPS during rough moments ({p95:.1f} ms)" if p95 > 0 else ""
        head += f" - ~{1000.0 / p50:.0f} FPS typical ({p50:.1f} ms){rough}"
    head += f", with {clusters} freeze(s) over 100 ms (worst {mx:.0f} ms)."
    lines.append(head)
    if ps:
        gpu = _f((ps.get("gl_gpu_ms") or {}).get("p50"))
        render = _f((ps.get("render_ms") or {}).get("p50"))
        swap = _f(((ps.get("phase_breakdown") or {}).get("swap") or {}).get("p50"))
        cpu_work = max(0.0, render - swap)
        if gpu > 0 and cpu_work > 0:
            if gpu >= 1.1 * cpu_work:
                lines.append(f"Limiting factor: GPU - {gpu:.1f} ms of GPU work per frame vs {cpu_work:.1f} ms of CPU render work.")
            elif cpu_work >= 1.1 * gpu:
                lines.append(f"Limiting factor: CPU (main/render thread) - {cpu_work:.1f} ms of CPU work vs {gpu:.1f} ms of GPU work per frame.")
            else:
                lines.append(f"Limiting factor: balanced - {cpu_work:.1f} ms CPU vs {gpu:.1f} ms GPU per frame.")
        gpu_bd = ps.get("gpu_phase_breakdown") or {}
        if gpu_bd:
            top_k, top_v = max(gpu_bd.items(), key=lambda kv: _f((kv[1] or {}).get("p50")))
            glbl = _gpu_label(top_k, top_v.get('label', top_k))
            lines.append(
                f"Biggest tunable cost: {glbl} {_f(top_v.get('p50')):.1f} ms "
                f"({_f(top_v.get('pct_of_gpu_p50')):.0f}% of GPU time)."
            )
        hs = classify_hitches(ps)
        grouped_total = sum(g["count"] for g in hs["groups"])
        parts = [f"{g['count']}x {_COMPONENT_LABELS.get(g['kind'], g['kind']).lower()}" for g in hs["groups"][:3]]
        if hs["boundary"]:
            parts.append(f"{len(hs['boundary'])}x at capture start/stop (ignore)")
        if parts:
            suffix = f" (out of {clusters} cluster(s))" if clusters > grouped_total and not hs["boundary"] else ""
            lines.append("Freezes: " + ", ".join(parts) + suffix + ".")
    lines.append("")
    return lines


def _frame_time_lines(r: Any, ps: Dict[str, Any], spark: Dict[str, Any]) -> List[str]:
    lines = ["## Where Frame Time Goes"]
    render = _f((ps.get("render_ms") or {}).get("p50"))
    p50 = _f(getattr(r, "p50_ms", 0.0))
    if render > 0 and p50 > 0 and 1.0 <= (p50 - render) <= 0.6 * p50:
        lines.append(
            f"Each frame takes ~{p50:.1f} ms (~{1000.0 / p50:.0f} FPS): {render:.1f} ms CPU work + ~{p50 - render:.1f} ms "
            f"waiting on the GPU / frame cap."
        )
    gpu_bd = ps.get("gpu_phase_breakdown") or {}
    if gpu_bd:
        gpu_p50 = _f((ps.get("gl_gpu_ms") or {}).get("p50"))
        lines.extend([
            "",
            f"### GPU Passes (typical total: {gpu_p50:.1f} ms)",
            "| GPU Pass                      | Typical ms | Share | Bar          |",
            "|-------------------------------|-----------:|------:|--------------|",
        ])
        shown = 0.0
        for k, v in sorted(gpu_bd.items(), key=lambda kv: -_f((kv[1] or {}).get("p50")))[:6]:
            if not isinstance(v, dict):
                continue
            pct = _f(v.get("pct_of_gpu_p50"))
            shown += _f(v.get("p50"))
            glbl = _gpu_label(k, v.get('label', k))
            lines.append(
                f"| {glbl:<29} | {_f(v.get('p50')):10.2f} | {pct:4.0f}% | {_bar(pct)} |"
            )
        rest = gpu_p50 - shown
        if gpu_p50 > 0 and rest > 0.3:
            rest_pct = max(0.0, (rest / gpu_p50) * 100.0)
            lines.append(
                f"| {'Other GPU Work':<29} | {rest:10.2f} | {rest_pct:4.0f}% | {_bar(rest_pct)} |"
            )
    phases = ps.get("phase_breakdown") or {}
    tick_d = ps.get("tick_detail") or {}
    if phases:
        lines.extend([
            "",
            "### CPU Phases (ms per frame)",
            "| CPU Phase                    | Typical | Slow (p95) |  Worst | Share |",
            "|------------------------------|--------:|-----------:|-------:|------:|",
        ])
        negligible: List[str] = []
        drilldowns: List[str] = []
        ordered = sorted(
            ((k, v) for k, v in phases.items() if isinstance(v, dict)),
            key=lambda kv: -_f(kv[1].get("p95")),
        )
        for k, v in ordered:
            p50v, p95v, mxv = _f(v.get("p50")), _f(v.get("p95")), _f(v.get("max"))
            label = _cpu_label(k, v.get("label", k))
            if p50v < 0.05 and p95v < 0.5 and mxv < 20.0:
                negligible.append(label)
                continue
            pct_f = _f(v.get("pct_of_frame_p50"))
            lines.append(
                f"| {label:<28} | {p50v:7.2f} | {p95v:10.2f} | {mxv:6.1f} | {pct_f:4.0f}% |"
            )
            phase_notes: List[str] = []
            if k == "tick" and tick_d:
                when = tick_d.get("when_ticking") or {}
                phase_notes.append(
                    f"ticks run 20x/s, so only {_f(tick_d.get('pct_of_frames')):.0f}% of frames contain one: "
                    f"{_f(when.get('p50')):.1f} ms per tick (p95 {_f(when.get('p95')):.1f}), "
                    f"~{_f(tick_d.get('mean_ms_per_frame')):.1f} ms/frame averaged"
                )
            for dl in _drill(spark, k, indent=""):
                phase_notes.append(dl.lstrip("↳ ").strip())
            if k == "hud":
                hb = (ps.get("hud_breakdown") or {}).get("layers") or []
                for hl in hb[:3]:
                    phase_notes.append(
                        f"HUD layer {hl.get('name')} [{hl.get('mod')}]: mean {_f(hl.get('mean_ms')):.2f} ms, "
                        f"max {_f(hl.get('max_ms')):.1f} ms ({_f(hl.get('pct_of_hud')):.0f}% of HUD)"
                    )
            if phase_notes:
                drilldowns.append(f"   - **{label}:** " + " | ".join(phase_notes))
        if negligible:
            lines.append(f"Negligible (<0.5 ms p95): {', '.join(negligible)}")
        if drilldowns:
            lines.append("Phase drill-downs:")
            lines.extend(drilldowns)
    lines.append("")
    return lines


def _thread_state_lines(spark: Dict[str, Any]) -> List[str]:
    cls = classify_render_thread_time(spark)
    if not cls["samples"]:
        return []
    lines = [f"## Render Thread: Working vs Waiting  ({cls['samples']} samples)"]
    if not cls["waiting"]:
        lines.append("   No dominant wait patterns found; the thread looks mostly busy.")
        lines.append("")
        return lines
    lines.extend([
        f"Waiting at least {cls['waiting_pct']:.0f}%  |  Working/other {cls['working_pct']:.0f}%",
        "",
        "| Render Thread Wait Reason                 | Share  | Bar          |",
        "|-------------------------------------------|-------:|--------------|",
    ])
    for w in cls["waiting"]:
        lines.append(f"| {str(w['label']):<41} | {w['pct']:5.1f}% | {_bar(w['pct'])} |")
    if cls["waiting_pct"] >= 20.0:
        lines.append(
            "→ The render thread is idle a lot of the time: optimizing CPU code won't raise FPS here; "
            "lowering GPU cost or raising the frame cap will."
        )
    lines.append("")
    return lines


def _stall_lines(ps: Dict[str, Any]) -> List[str]:
    hs = classify_hitches(ps)
    lines = [f"## Freezes & Stutters (frames >= {STALL_MS:.0f} ms)"]
    if not hs["groups"] and not hs["boundary"]:
        lines.append("   None among the worst recorded frames.")
        lines.append("")
        return lines
    for g in hs["groups"]:
        rng = f"{g['min']:.0f} ms" if abs(g["max"] - g["min"]) < 1.0 else f"{g['min']:.0f}-{g['max']:.0f} ms"
        when = ""
        if g["times"]:
            when = ", at " + ", ".join(f"{t:.0f}s" for t in sorted(g["times"])[:5])
        lines.append(f"   {g['count']}x {_COMPONENT_LABELS.get(g['kind'], g['kind'])} ({rng}{when})")
        advice = _HITCH_ADVICE.get(g["kind"])
        if advice:
            lines.append(f"      → {advice}")
    if hs["boundary"]:
        worst = max(b["ms"] for b in hs["boundary"])
        lines.append(
            f"   {len(hs['boundary'])}x within {BOUNDARY_S:.1f} s of capture start/stop (up to {worst:.0f} ms) - "
            f"almost certainly your own alt-tab/click to start or stop the capture; ignore."
        )
    lines.append("")
    return lines


def _friendly_suspect(it: Dict[str, Any]) -> Tuple[str, str, str]:
    title = str(it.get("suspect") or "")
    ev = str(it.get("evidence") or "")
    fix = str(it.get("actionable_fix") or "")
    m_gpu = re.match(r"In-Game GPU Pass Bottleneck:\s*(.+?)\s*\((p50=[^)]+)\)", title)
    if m_gpu:
        raw_lbl = m_gpu.group(1).strip()
        friendly = _gpu_label(raw_lbl, raw_lbl)
        m_pct = re.search(r"p50=([\d.]+)\s*ms\s*/\s*([\d.]+%)", m_gpu.group(2))
        if m_pct:
            title = f"Heavy {friendly} ({m_pct.group(1)} ms - {m_pct.group(2)} of GPU time)"
        else:
            title = f"Heavy {friendly} ({m_gpu.group(2)})"
    ev = re.sub(r"GL_TIMESTAMP GPU p50=([\d.]+)\s*ms\s*\(p95=[\d.]+\s*ms\)\.\s*", r"GPU averages \1 ms/frame. ", ev)
    for raw_n, nice_n in _FRIENDLY_GPU_LABELS.items():
        ev = ev.replace(raw_n, nice_n)
    return title, ev, fix


def _suspect_lines(r: Any) -> List[str]:
    lines = ["## Top Suspects & Actionable Fixes (Mods / Config / Runtime)"]
    items = [i for i in (getattr(r, "top_suspects_and_fixes", None) or []) if isinstance(i, dict) and not _is_idle_wait_hotspot(i)]
    seen: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    for it in items:
        theme = _suspect_theme(it)
        if theme in seen:
            seen[theme]["_merged"] = seen[theme].get("_merged", 0) + 1
            continue
        seen[theme] = dict(it)
        order.append(theme)
    if not order:
        status = str(getattr(r, "overall_status", ""))
        if status in ("SMOOTH_PERFORMANCE", "CLEAN_PERFORMANCE"):
            lines.append("- No problematic mods, config bottlenecks, or runtime stalls detected in this session.")
        else:
            lines.append("- No actionable suspects remain (see 'Checked And Cleared' below).")
        lines.append("")
        return lines
    for idx, theme in enumerate(order[:5], 1):
        it = seen[theme]
        title, ev, fix = _friendly_suspect(it)
        merged = f"  (+{it['_merged']} related finding(s) merged)" if it.get("_merged") else ""
        lines.append(f"{idx}. [{it.get('severity', 'MODERATE')}] {_clip(title, 120)}{merged}")
        lines.append(f"   Why: {_clip(ev, 210)}")
        lines.append(f"   Fix: {_clip(fix, 320)}")
    lines.append("")
    return lines


def _friendly_cleared_line(sub: str, rat: str) -> Optional[str]:
    low = sub.lower()
    if "gpu 3d engine" in low:
        m = re.search(r"(\d+(?:\.\d+)?)%", rat)
        if m and float(m.group(1)) >= 85.0:
            # 90%+ GPU usage is a real FPS bottleneck, not "cleared"
            return None
        return f"GPU wasn't maxed out ({rat})."
    if "render thread cpu" in low:
        m = re.search(r"\((\d+(?:\.\d+)?)%\s+vs", rat)
        pct = m.group(1) if m else None
        return f"Main game thread CPU stayed moderate (~{pct}%) - not CPU-maxed." if pct else "Main game thread CPU wasn't maxed out."
    if "multi-core process cpu" in low:
        m = re.search(r"\((\d+(?:\.\d+)?)%\s+total host load\)", rat)
        pct = m.group(1) if m else None
        return f"Total CPU load stayed low (~{pct}% across all cores)." if pct else "Total CPU load stayed low across all cores."
    if "distant horizons background" in low:
        return "Distant Horizons background chunk builders were idle."
    if "java monitor contention" in low:
        return "No Java thread-lock freezes detected."
    return f"{sub}: {_clip(rat, 120)}"


def _cleared_lines(r: Any) -> List[str]:
    disc = getattr(r, "discovery", None)
    lines: List[str] = []
    if isinstance(disc, dict):
        for sa in disc.get("suspect_assessments") or []:
            if str(sa.get("verdict", "")).upper() in ("REJECTED", "NOT_PRIMARY"):
                msg = _friendly_cleared_line(str(sa.get("subsystem") or ""), str(sa.get("rationale") or ""))
                if msg:
                    lines.append(f"   ✓ {msg}")
        for ro in disc.get("ruled_out_issues") or []:
            lines.append(f"   ✓ (you ruled out) {_clip(ro.get('title') or ro.get('issue_id'), 100)}")
    if not lines:
        return []
    return ["## Checked And Cleared"] + lines[:7] + [""]


def _notes_lines(r: Any, ps: Optional[Dict[str, Any]]) -> List[str]:
    lines = ["## Capture Notes"]
    probe_cnt = ps.get("analyzed_frame_count", ps.get("frame_count", 0)) if ps else 0
    lines.append(
        f"   Captured {getattr(r, 'total_frames_observed', 0)} frames"
        + (f" ({probe_cnt} with detailed in-game timers)" if ps else "")
        + "."
    )
    warm = _f(getattr(r, "capture_warmup_s", 0.0))
    if warm > 0:
        lines.append(
            f"   First {warm:.0f} s treated as warm-up "
            f"({getattr(r, 'warmup_frames_excluded', 0)} frames excluded from the verdict)."
        )
    lines.append("   Raw tables, findings and call stacks behind this summary are in FULL EVIDENCE below.")
    lines.append("")
    return lines


def format_duration_short(seconds: Optional[float]) -> str:
    if seconds is None:
        return "--"
    try:
        val = float(seconds)
    except (TypeError, ValueError):
        return "--"
    if val <= 0.0:
        return "--"
    total = int(round(val))
    if total < 60:
        return f"{total}s"
    mins, secs = divmod(total, 60)
    if mins < 60:
        return f"{mins}m {secs}s"
    hrs, mins = divmod(mins, 60)
    return f"{hrs}h {mins}m"


_SHORT_GPU_PASS_TITLES = {
    "Iris Composite/Shaders GPU": "Shaders GPU",
    "Shader Post-Processing (Iris)": "Shaders GPU",
    "Distant Horizons GPU": "Distant Horizons GPU",
    "SuperResolution Upscale GPU": "Upscaler GPU",
    "Iris Shadows GPU": "Shadows GPU",
    "Sodium Terrain GPU": "Terrain GPU",
    "Particles GPU": "Particles GPU",
    "Entities GPU": "Entities GPU",
}


def short_bottleneck_label(
        top_suspect: Optional[Dict[str, Any]],
        hyp: Any = None,
        overall_status: str = "") -> Tuple[str, str]:
    """Return a concise (title, subtitle) for the GUI Performance Bottleneck card."""
    if not isinstance(top_suspect, dict) or not top_suspect:
        if str(overall_status or "") in ("SMOOTH_PERFORMANCE", "CLEAN_PERFORMANCE"):
            return ("None", "running smoothly")
        if hyp is not None:
            cat = str(getattr(hyp, "category", None) or "").strip()
            if cat and cat.upper() not in ("UNKNOWN", "NO_SIGNIFICANT_PERFORMANCE_DEGRADATION"):
                return (_clip(cat.replace("_", " ").title(), 26), "from frame data")
        return ("None", "no clear bottleneck")

    title = str(top_suspect.get("suspect") or top_suspect.get("subsystem") or "").strip()

    m_gpu = re.match(r"In-Game GPU Pass Bottleneck:\s*(.+?)(?:\s*\(([^)]+)\))?$", title)
    if m_gpu:
        raw_pass = m_gpu.group(1).strip()
        short_t = _SHORT_GPU_PASS_TITLES.get(raw_pass, _clip(raw_pass, 24))
        stats = m_gpu.group(2) or ""
        m_pct = re.search(r"p50=([\d.]+)\s*ms\s*/\s*([\d.]+%)", stats)
        sub = f"{m_pct.group(1)} ms ({m_pct.group(2)} of GPU)" if m_pct else "heaviest GPU pass"
        return (short_t, sub)

    m_phase = re.match(r"In-Game Render Phase Bottleneck:\s*(.+?)(?:\s*\(([^)]+)\))?$", title)
    if m_phase:
        raw_ph = m_phase.group(1).strip()
        short_t = _clip(_cpu_label(raw_ph, raw_ph), 24)
        stats = m_phase.group(2) or ""
        m_pct = re.search(r"p50=([\d.]+)\s*ms\s*/\s*([\d.]+%)", stats)
        sub = f"{m_pct.group(1)} ms ({m_pct.group(2)} of frame)" if m_pct else "heaviest CPU phase"
        return (short_t, sub)

    m_mod = re.match(r"In-Game Spark Profiler Hotspot:\s*`([^`]+)`(?:\s*\(([^)]+)\))?", title)
    if m_mod:
        mod_id = m_mod.group(1).strip()
        if mod_id.startswith("mod:"):
            mod_id = mod_id[4:]
        stats = m_mod.group(2) or ""
        m_pct = re.search(r"([\d.]+%)\s+total", stats)
        sub = f"{m_pct.group(1)} of render thread" if m_pct else "mod hotspot"
        return (_clip(f"Mod: {mod_id}", 24), sub)

    low = title.lower()
    if "gpu 3d saturation" in low:
        m_pct = re.search(r"([\d.]+%)", title)
        return ("GPU Saturated", f"{m_pct.group(1)} 3D load" if m_pct else "no GPU headroom")
    if "window event poll" in low or "glfwpollevents" in low:
        return ("Windows Freeze", "window/input pause")
    if "gpu fence wait" in low or "glclientwaitsync" in low:
        return ("GPU Backlog", "waiting on GPU")
    if "gpu / swap" in low:
        m_p = re.search(r"GL GPU p95=([\d.]+\s*ms)", title)
        return ("GPU / Swap Stall", f"GPU spikes to {m_p.group(1)}" if m_p else "display backpressure")
    if "client tick" in low:
        m_max = re.search(r"max=([\d.]+\s*ms)", title)
        return ("Client Tick", f"worst {m_max.group(1)}" if m_max else "tick spikes")
    if "stop-the-world" in low or "safepoint" in low:
        m_max = re.search(r"Max\s+([\d.]+\s*ms)", title, re.IGNORECASE)
        return ("JVM Pauses", f"worst {m_max.group(1)}" if m_max else "GC / safepoint")

    cleaned = re.sub(r"^In-Game\s+", "", title)
    cleaned = re.sub(r"\s*\([^)]*\)\s*$", "", cleaned).strip()
    return (_clip(cleaned or "Unknown", 24), "")


def is_idle_wait_hotspot(item: Dict[str, Any]) -> bool:
    return _is_idle_wait_hotspot(item)


_ASSESSMENT_SHORT_NAMES = {
    "render thread cpu saturation": "Main CPU",
    "multi-core process cpu saturation": "Total CPU",
    "gpu 3d engine saturation": "GPU Load",
    "distant horizons background workers": "DH Workers",
    "java monitor contention": "Java Locks",
    "native driver graphics dispatch": "GPU Driver",
}


def format_suspect_row(kind: str, item: Dict[str, Any]) -> Dict[str, str]:
    """Build concise (name, status, finding, detail) values for the Suspects sidebar."""
    item = item if isinstance(item, dict) else {}
    if kind == "active_issue":
        short_name, _ = short_bottleneck_label(item)
        sev = str(item.get("severity") or "MODERATE").upper()
        title = str(item.get("suspect") or item.get("subsystem") or "")
        low = title.lower()
        if "gpu pass bottleneck" in low:
            finding = "Heaviest GPU pass"
        elif "render phase bottleneck" in low:
            finding = "Heavy CPU phase"
        elif "spark profiler hotspot" in low:
            finding = "Mod hotspot"
        elif "gpu 3d saturation" in low:
            finding = "GPU maxed out"
        elif "window event poll" in low or "glfwpollevents" in low:
            finding = "Windows paused window"
        elif "gpu fence wait" in low or "glclientwaitsync" in low:
            finding = "Waiting on GPU"
        elif "gpu / swap" in low:
            finding = "Display backlog"
        elif "client tick" in low:
            finding = "Tick spikes"
        elif "stop-the-world" in low or "safepoint" in low:
            finding = "JVM pauses"
        else:
            finding = _clip(re.sub(r"\([^)]*\)", "", title), 24)
        ev = str(item.get("evidence") or "").strip()
        fix = str(item.get("actionable_fix") or "").strip()
        detail = f"{ev}\nFix: {fix}".strip() if fix else (ev or title)
        return {"name": short_name, "status": sev, "finding": finding, "detail": detail}

    if kind == "ruled_out":
        raw_t = str(item.get("title") or item.get("issue_id") or "Hypothesis")
        clean_t = re.sub(r"\s*\([^)]*\)", "", raw_t).replace("Frame Pacing", "Pacing").strip()
        note = str(item.get("user_note") or "Tested & ruled out by you")
        rid = str(item.get("issue_id") or "")
        return {
            "name": _clip(clean_t, 22),
            "status": "RULED OUT",
            "finding": "Dismissed by you",
            "detail": f"{raw_t}\n{note}" + (f" ({rid})" if rid else ""),
        }

    # kind == "assessment"
    sub = str(item.get("subsystem") or "Unknown")
    sub_low = sub.lower()
    if "iris shader pipeline" in sub_low:
        name = "Shader Pack"
    else:
        name = _ASSESSMENT_SHORT_NAMES.get(sub_low)
        if not name:
            clean_sub = re.sub(r"\s*\([^)]*\)", "", sub).strip()
            name = _clip(clean_sub, 22)

    verdict = str(item.get("verdict") or "UNMEASURED").upper()
    if verdict in ("POSSIBLE_CONTRIBUTOR", "LIKELY_CONTRIBUTOR"):
        status = "POSSIBLE"
    elif verdict in ("REJECTED", "NOT_PRIMARY"):
        status = "CLEARED"
    else:
        status = "INFO"

    rat = str(item.get("rationale") or "").strip()
    if "render thread cpu" in sub_low:
        finding = "Not CPU-maxed"
    elif "multi-core process cpu" in sub_low:
        finding = "Low CPU load"
    elif "distant horizons background" in sub_low:
        finding = "Workers idle"
    elif "java monitor" in sub_low:
        finding = "No lock freezes"
    elif "iris shader pipeline" in sub_low:
        finding = "Active shaderpack"
    elif "native driver graphics" in sub_low:
        finding = "Native GL work"
    elif "gpu 3d engine" in sub_low:
        m = re.search(r"(\d+(?:\.\d+)?)%", rat)
        finding = "GPU maxed out" if (m and float(m.group(1)) >= 85.0) else "Flat during freezes"
    else:
        finding = _clip(re.sub(r"\([^)]*\)", "", rat), 24) or status.title()

    return {"name": name, "status": status, "finding": finding, "detail": f"{sub}: {rat}".strip(": ")}


def pick_primary_bottleneck(
        top_suspects: Optional[List[Dict[str, Any]]],
        hyp: Any = None,
        overall_status: str = "") -> Tuple[str, str]:
    filtered = [
        it for it in (top_suspects or [])
        if isinstance(it, dict) and not _is_idle_wait_hotspot(it)
    ]
    return short_bottleneck_label(filtered[0] if filtered else None, hyp=hyp, overall_status=overall_status)


def build_summary_lines(r: Any) -> List[str]:
    ea = getattr(r, "enhanced_analysis", None)
    ea = ea if isinstance(ea, dict) else {}
    ps = ea.get("probe_summary") if isinstance(ea.get("probe_summary"), dict) else None
    if ps and ps.get("probe_status") != "RECORDED":
        ps = None
    spark = (ps or {}).get("spark_profile") or {}
    lines = [
        "==================================================",
        f"# RedstoneTrace Performance Report - {getattr(r, 'session_id', 'session')}",
        "==================================================",
        "",
    ]
    lines += _verdict_lines(r, ps)
    if ps:
        lines += _frame_time_lines(r, ps, spark)
        lines += _thread_state_lines(spark)
        lines += _stall_lines(ps)
    lines += _suspect_lines(r)
    lines += _cleared_lines(r)
    lines += _notes_lines(r, ps)
    return lines
