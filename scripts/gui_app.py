"""
Valinor Diagnostics - Autonomous Performance Investigator & Diagnostic Application

Design Principles:
1. One dominant result: How is Minecraft doing?
2. One dominant primary finding: What is the most important issue found?
3. Actionable fix: What should I do about it?
4. Clean supporting metrics: Frame-time tail behavior presented as supporting evidence.
5. De-emphasized secondary checks: Subsystem check status & ruled-out suspects kept calm.
6. Crisp, native DPI-aware rendering on Windows (Direct Windows Per-Monitor DPI scaling).
7. Restrained semantic color system: Slate/Charcoal surface, single cyan accent, semantic status.

Operates 100% externally without modifying or injecting code into Valinor.
"""

import os
import sys
import time
import json
import datetime
import tempfile
import threading
import ctypes
import tkinter as tk
from tkinter import ttk, messagebox
from collections import deque
from typing import Dict, List, Optional, Any, Tuple

# Enable Windows High-DPI awareness before Tkinter initializes to ensure crisp native rendering.
# Tries SetProcessDpiAwarenessContext (Per-Monitor V2, Windows 10 1703+) first,
# then falls back to SetProcessDpiAwareness(2) (PROCESS_PER_MONITOR_DPI_AWARE / V1),
# and finally SetProcessDPIAware() (System DPI).
try:
    # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
except Exception:
    try:
        # PROCESS_PER_MONITOR_DPI_AWARE = 2 (Win 8.1+)
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
from app_paths import get_app_dir, get_resource_path
BASE_DIR = get_app_dir()
for _p in (BASE_DIR, SCRIPTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from telemetry_engine import (
    ProcessDetector, TelemetryCollector, CpuTopology,
    ModDiscoveryEngine, ShaderDiscoveryEngine, ModMetadata,
    PresentMonDiscovery, PresentMonFrameWorker, InstanceConfigInspector,
    is_process_elevated, get_primary_display_info,
)
from asynchronous_jfr_engine import find_jdk_tool
from autonomous_investigator import AutonomousPerformanceInvestigator, AutonomousInvestigationReport
from issue_candidate_engine import RuledOutHypothesesStore
from report_summary import format_duration_short, format_suspect_row, is_idle_wait_hotspot, pick_primary_bottleneck
from crt_theme import (
    OVERWORLD_CRT,
    DitheredActivityBar,
    DitheredAmbientBackdrop,
    DitheredBanner,
    DitheredEdgeStrip,
    apply_wireframe_variant,
    contrast_fg_for_bg,
    resolve_crt_mono_font,
    style_wireframe_button,
)

RAW_TELEMETRY_DIR = os.path.join(BASE_DIR, "raw_telemetry")
REPORTS_DIR = os.path.join(BASE_DIR, "reports")
ICON_ICO = get_resource_path("icon.ico")

# =============================================================================
# UI REFRESH & BUFFER CONFIGURATION CONSTANTS
# =============================================================================
UI_POLL_INTERVAL_MS = 500               # Live UI refresh cadence (2 Hz) when idle
UI_POLL_INTERVAL_CAPTURING_MS = 2000    # Reduced UI refresh cadence (0.5 Hz) during active capture
RECENT_SAMPLES_BUFFER_MAXLEN = 300      # Rolling 1 Hz sample history retained for timeline plotting
MAX_DETECTED_SPIKES_HISTORY = 200       # Maximum hitch events retained in memory and UI tree
TIMELINE_DEFAULT_MEDIAN_MS = 16.6       # Baseline frame interval (60 FPS) when median is not yet available
TIMELINE_MAX_SCALE_MS = 150.0           # Vertical axis ceiling (ms) for the live timeline canvas
DEFAULT_MAX_HEAP_FALLBACK_MB = 8192     # Display fallback if -XX:MaxHeapSize is unavailable

# =============================================================================
# MINECRAFT OVERWORLD CRT / RETROWAVE PALETTE
# =============================================================================
BG_PRIMARY = OVERWORLD_CRT["bg_app"]
BG_SURFACE = OVERWORLD_CRT["bg_surface"]
BG_ELEVATED = OVERWORLD_CRT["bg_elevated"]
BORDER_SUBTLE = OVERWORLD_CRT["border_subtle"]
BORDER_STRONG = OVERWORLD_CRT["border_strong"]

# Monospace CRT phosphor & earthen dirt typography colors:
TEXT_PRIMARY = OVERWORLD_CRT["fg_primary"]
TEXT_SECONDARY = OVERWORLD_CRT["fg_secondary"]
TEXT_MUTED = OVERWORLD_CRT["fg_muted"]

# Grass green / water cyan / amber / crimson semantic accents:
ACCENT_PRIMARY = OVERWORLD_CRT["accent_primary"]
ACCENT_FOCUS = OVERWORLD_CRT["fg_accent"]
ACCENT_WATER = OVERWORLD_CRT["accent_water"]
COLOR_SUCCESS = OVERWORLD_CRT["status_success"]
COLOR_WARNING = OVERWORLD_CRT["status_warning"]
COLOR_DANGER = OVERWORLD_CRT["status_danger"]


class DashboardApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.is_elevated: bool = is_process_elevated()
        self.presentmon_info: Dict[str, Any] = PresentMonDiscovery.find_executable()
        title_suffix = " [Administrator]" if self.is_elevated else " [Standard User — PresentMon Requires Admin]"
        self.root.title(f"RedstoneTrace — Minecraft Performance Diagnostics{title_suffix}")
        self.root.geometry("960x780")
        self.root.minsize(420, 420)
        self.root.configure(bg=BG_PRIMARY)

        # Set DPI scale awareness for Tkinter
        try:
            dpi = root.winfo_fpixels('1i')
            root.tk.call('tk', 'scaling', dpi / 72.0)
        except Exception:
            pass

        if os.path.exists(ICON_ICO):
            try:
                self.root.iconbitmap(ICON_ICO)
            except Exception:
                pass

        # Telemetry & capture state
        self.collector: Optional[TelemetryCollector] = None
        self.attached_pid: Optional[int] = None
        self.is_monitoring: bool = False
        self.is_capturing: bool = False
        self.capture_mode: str = "Deep"
        self.capture_start_time: Optional[float] = None
        self._last_auto_scan_mono: float = 0.0
        self._is_auto_scanning: bool = False
        self.detected_processes: List[Dict[str, Any]] = []
        self.recent_samples: deque = deque(maxlen=RECENT_SAMPLES_BUFFER_MAXLEN)
        self.detected_spikes: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []

        # Current loaded investigation
        self.current_report: Optional[AutonomousInvestigationReport] = None

        # Discovered inventory & display profile
        self.display_info: Dict[str, Any] = get_primary_display_info()
        self.attached_instance_info: Dict[str, Any] = {}
        self.discovered_mods: List[ModMetadata] = []
        self.discovered_shaders_info: Dict[str, Any] = {}
        self.discovered_instance_cfg: Dict[str, Any] = {}

        # Rolling graph buffers (60 samples)
        default_ms = float(self.display_info.get('frame_budget_ms', TIMELINE_DEFAULT_MEDIAN_MS))
        self.frame_history = deque([default_ms]*60, maxlen=60)

        # Build UI layout with Minecraft Overworld CRT theme
        self.font_mono: str = resolve_crt_mono_font(root)
        self._ov_compact: Optional[bool] = None
        self._hdr_compact: Optional[bool] = None
        self._apply_styles()
        self._build_header()
        self._build_tabs()
        try:
            self.root.bind("<Configure>", self._on_root_configure, add="+")
        except Exception:
            pass

        # Initial data discovery (defer process scan slightly so window paints first)
        self._refresh_inventory()
        self._refresh_sessions()
        self._schedule_update()
        try:
            self.root.after(150, lambda: self._refresh_processes(auto_attach=True))
        except Exception:
            pass
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _on_close(self):
        """Ensures collector is cleanly stopped when the application window closes."""
        if self.collector:
            try:
                self.collector.stop()
            except Exception:
                pass
            self.collector = None
        self.root.destroy()

    # =========================================================================
    # STYLING & PALETTE DEFINITION
    # =========================================================================
    def _apply_styles(self):
        style = ttk.Style()
        style.theme_use('clam')
        mono = getattr(self, 'font_mono', 'Consolas')
        sel_fg = contrast_fg_for_bg(ACCENT_PRIMARY)

        # Global Notebook Tabs styling (CRT hardware chrome)
        style.configure('TNotebook', background=BG_PRIMARY, borderwidth=0)
        style.configure(
            'TNotebook.Tab',
            background=BG_SURFACE,
            foreground=TEXT_MUTED,
            padding=[16, 8],
            font=(mono, 9, 'bold'),
            borderwidth=1,
        )
        style.map(
            'TNotebook.Tab',
            background=[('selected', OVERWORLD_CRT['bg_btn_primary']), ('active', BG_ELEVATED)],
            foreground=[('selected', OVERWORLD_CRT['fg_heading']), ('active', TEXT_PRIMARY)],
        )

        # Treeview styling (Crisp 1px terminal grid)
        style.configure(
            'Treeview',
            background=BG_SURFACE,
            foreground=TEXT_PRIMARY,
            fieldbackground=BG_SURFACE,
            rowheight=26,
            font=(mono, 9),
            borderwidth=0,
        )
        style.configure(
            'Treeview.Heading',
            background=BG_ELEVATED,
            foreground=TEXT_MUTED,
            font=(mono, 8, 'bold'),
            borderwidth=1,
            relief=tk.FLAT,
        )
        style.map('Treeview', background=[('selected', ACCENT_PRIMARY)], foreground=[('selected', sel_fg)])

        # Combobox & PanedWindow styling
        style.configure(
            'TCombobox',
            fieldbackground=OVERWORLD_CRT['bg_input'],
            background=BG_ELEVATED,
            foreground=TEXT_PRIMARY,
            arrowcolor=ACCENT_WATER,
            borderwidth=1,
        )
        style.map('TCombobox', fieldbackground=[('readonly', OVERWORLD_CRT['bg_input'])], selectbackground=[('readonly', BG_ELEVATED)])
        style.configure('TPanedwindow', background=BG_PRIMARY)

    # =========================================================================
    # TOP HEADER & INSTANCE STATUS
    # =========================================================================
    def _build_header(self):
        mono = getattr(self, 'font_mono', 'Consolas')

        # 8x8 Bayer-dithered Minecraft grass-overhang into dirt-block header banner
        self.top_dither_banner = DitheredBanner(self.root, style="grass_dirt", height=16, bg=BG_PRIMARY)
        self.top_dither_banner.pack(fill=tk.X)

        header_f = tk.Frame(self.root, bg=BG_PRIMARY, padx=18, pady=10)
        header_f.pack(fill=tk.X)

        # Title block
        left_f = tk.Frame(header_f, bg=BG_PRIMARY)
        left_f.pack(side=tk.LEFT)
        title_row = tk.Frame(left_f, bg=BG_PRIMARY)
        title_row.pack(anchor="w")
        tk.Label(
            title_row,
            text="> REDSTONETRACE",
            font=(mono, 13, "bold"),
            fg=OVERWORLD_CRT["fg_heading"],
            bg=BG_PRIMARY
        ).pack(side=tk.LEFT)

        pm_disc = getattr(self, 'presentmon_info', None) or PresentMonDiscovery.find_executable()
        pm_found = (pm_disc.get('status') == 'PRESENTMON_FOUND')
        if self.is_elevated and pm_found:
            self._priv_full = "  [ADMIN • PresentMon Ready]"
            self._priv_short = " [ADMIN]"
            priv_fg = COLOR_SUCCESS
        elif not self.is_elevated and pm_found:
            self._priv_full = "  [STANDARD USER • Run as Admin for ETW Frame Capture]"
            self._priv_short = " [STD USER]"
            priv_fg = COLOR_WARNING
        else:
            self._priv_full = "  [PresentMon Binary Not Found]"
            self._priv_short = " [NO PM]"
            priv_fg = COLOR_DANGER

        self.lbl_priv_status = tk.Label(
            title_row,
            text=self._priv_full,
            font=(mono, 8, "bold"),
            fg=priv_fg,
            bg=BG_PRIMARY
        )
        self.lbl_priv_status.pack(side=tk.LEFT, padx=(6, 0))

        self.lbl_target_sub = tk.Label(
            left_f,
            text="Automatically connects when Minecraft is running",
            font=(mono, 8),
            fg=TEXT_MUTED,
            bg=BG_PRIMARY
        )
        self.lbl_target_sub.pack(anchor="w", pady=(2, 0))

        # Automatic connection status
        right_f = tk.Frame(header_f, bg=BG_PRIMARY)
        right_f.pack(side=tk.RIGHT)

        self.lbl_conn_status = tk.Label(
            right_f,
            text="● Waiting for Minecraft...",
            font=(mono, 9, "bold"),
            fg=TEXT_MUTED,
            bg=BG_PRIMARY
        )
        self.lbl_conn_status.pack(side=tk.RIGHT, padx=(10, 0))

        # Bayer-dithered earthen dirt separator line (flashes phosphor green on tab switches)
        self.header_divider = DitheredBanner(self.root, style="dirt_rule", height=6, bg=BG_PRIMARY)
        self.header_divider.pack(fill=tk.X, padx=18)

    # =========================================================================
    # MAIN NOTEBOOK TABS
    # =========================================================================
    def _build_tabs(self):
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=18, pady=(8, 12))

        self.tab_overview = tk.Frame(self.notebook, bg=BG_PRIMARY, padx=10, pady=10)
        self.tab_investigate = tk.Frame(self.notebook, bg=BG_PRIMARY, padx=10, pady=10)
        self.tab_verification = tk.Frame(self.notebook, bg=BG_PRIMARY, padx=10, pady=10)

        self.notebook.add(self.tab_overview, text="Overview")
        self.notebook.add(self.tab_investigate, text="Investigate")
        self.notebook.add(self.tab_verification, text="History & Verify")
        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed, add="+")

        self._build_overview_tab()
        self._build_investigate_tab()
        self._build_verification_tab()

    def _on_tab_changed(self, _evt=None):
        """Trigger a brief 90ms phosphor strobe on the dithered header divider."""
        div = getattr(self, 'header_divider', None)
        if div is not None and hasattr(div, 'flash_strobe'):
            try:
                div.flash_strobe(90)
            except Exception:
                pass

    def _on_root_configure(self, event=None):
        """Adapt header, Overview layout, and typography smoothly to any window size."""
        if event is not None and getattr(event, 'widget', None) is not self.root:
            return
        try:
            w = int(getattr(event, 'width', 0) or self.root.winfo_width() or 960)
        except Exception:
            return
        if w <= 10:
            return
        self._reflow_header_layout(w)
        self._reflow_overview_layout(w)

    def _reflow_header_layout(self, width: int):
        compact = width < 760
        if compact == getattr(self, '_hdr_compact', None):
            return
        self._hdr_compact = compact
        lbl_p = getattr(self, 'lbl_priv_status', None)
        if lbl_p is not None:
            try:
                lbl_p.config(text=self._priv_short if compact else self._priv_full)
            except Exception:
                pass
        lbl_s = getattr(self, 'lbl_target_sub', None)
        if lbl_s is not None:
            try:
                lbl_s.config(wraplength=max(180, width - 220))
            except Exception:
                pass

    def _reflow_overview_layout(self, width: int):
        """Stack metric cards & scale typography/buttons when window is narrow or half-screen."""
        compact = width < 600
        if compact == getattr(self, '_ov_compact', None):
            return
        self._ov_compact = compact
        mono = getattr(self, 'font_mono', 'Consolas')
        cards = [
            getattr(self, 'card_ov_fps', None),
            getattr(self, 'card_ov_duration', None),
            getattr(self, 'card_ov_clusters', None),
        ]
        if any(c is None for c in cards):
            return
        for c in cards:
            try:
                c['frame'].pack_forget()
            except Exception:
                pass
        if compact:
            for i, c in enumerate(cards):
                c['frame'].config(padx=12, pady=8)
                c['val'].config(font=(mono, 14, "bold"))
                c['sub'].config(font=(mono, 8))
                c['frame'].pack(side=tk.TOP, fill=tk.X, pady=(0, 6 if i < 2 else 0))
            self.lbl_l1_status.config(font=(mono, 15, "bold"))
            self.lbl_l2_title.config(font=(mono, 13, "bold"))
            self.card_level1.pack_configure(pady=(0, 10))
            self._ov_stats_row.pack_configure(pady=(0, 10))
            self.card_level2.pack_configure(pady=(0, 10))
            self.btn_capture.config(font=(mono, 10, "bold"), padx=16, pady=6)
            self.btn_overview_investigate.config(font=(mono, 10, "bold"), padx=14, pady=6)
        else:
            paddings = ((0, 8), (8, 8), (8, 0))
            for c, px in zip(cards, paddings):
                c['frame'].config(padx=18, pady=16)
                c['val'].config(font=(mono, 20, "bold"))
                c['sub'].config(font=(mono, 9))
                c['frame'].pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=px)
            self.lbl_l1_status.config(font=(mono, 22, "bold"))
            self.lbl_l2_title.config(font=(mono, 17, "bold"))
            self.card_level1.pack_configure(pady=(0, 16))
            self._ov_stats_row.pack_configure(pady=(0, 16))
            self.card_level2.pack_configure(pady=(0, 16))
            self.btn_capture.config(font=(mono, 12, "bold"), padx=28, pady=10)
            self.btn_overview_investigate.config(font=(mono, 11, "bold"), padx=22, pady=10)

    # =========================================================================
    # TAB 1: OVERVIEW SCREEN (CALM, SPACIOUS AT-A-GLANCE SUMMARY)
    # =========================================================================
    def _build_overview_tab(self):
        mono = getattr(self, 'font_mono', 'Consolas')

        # 60-frame seamless 2x2px 8x8 Bayer-dithered Minecraft biome ambient backdrop
        self.ambient_backdrop = DitheredAmbientBackdrop(self.tab_overview, bg=BG_PRIMARY)
        self.ambient_backdrop.place(x=0, y=0, relwidth=1.0, relheight=1.0)
        tk.Misc.lower(self.ambient_backdrop)

        # ---------------------------------------------------------------------
        # 4. CLEAR BOTTOM ACTION BAR (PACKED FIRST SO IT NEVER CLIPS ON SHORT WINDOWS)
        # ---------------------------------------------------------------------
        bot_bar = tk.Frame(self.tab_overview, bg=BG_PRIMARY)
        bot_bar.pack(side=tk.BOTTOM, fill=tk.X, pady=(8, 0))

        self.dither_activity_bar = DitheredActivityBar(bot_bar, height=10, bg=BG_PRIMARY)
        self.dither_activity_bar.pack(fill=tk.X, pady=(0, 10))

        btn_row = tk.Frame(bot_bar, bg=BG_PRIMARY)
        btn_row.pack(fill=tk.X)

        self.btn_capture = tk.Button(
            btn_row,
            text="Capture",
            command=lambda: self._toggle_capture("Deep", async_stop=True, async_start=True),
            font=(mono, 12, "bold"),
            padx=28,
            pady=10,
            cursor="hand2",
        )
        style_wireframe_button(self.btn_capture, variant="primary")
        self.btn_capture.pack(side=tk.LEFT)
        self.btn_deep_cap = self.btn_capture
        self.btn_start_cap = self.btn_capture

        self.btn_overview_investigate = tk.Button(
            btn_row,
            text="Investigate",
            command=lambda: self._trigger_overview_investigation(async_ui=True),
            font=(mono, 11, "bold"),
            padx=22,
            pady=10,
            cursor="hand2",
        )
        style_wireframe_button(self.btn_overview_investigate, variant="water")
        self.btn_overview_investigate.pack(side=tk.RIGHT)

        opt_row = tk.Frame(bot_bar, bg=BG_PRIMARY)
        opt_row.pack(fill=tk.X, pady=(8, 0))

        self.lbl_cap_status = tk.Label(
            opt_row,
            text="Ready to capture",
            font=(mono, 8),
            fg=TEXT_MUTED,
            bg=BG_PRIMARY,
        )
        self.lbl_cap_status.pack(side=tk.LEFT)

        # ---------------------------------------------------------------------
        # 1. HERO VERDICT CARD (GRASS/DIRT BAYER EDGE STRIP + PHOSPHOR VERDICT)
        # ---------------------------------------------------------------------
        self.card_level1 = tk.Frame(
            self.tab_overview,
            bg=BG_SURFACE,
            highlightthickness=1,
            highlightbackground=BORDER_STRONG,
        )
        self.card_level1.pack(fill=tk.X, pady=(0, 16))

        DitheredEdgeStrip(self.card_level1, palette="grass_dirt", width=12, bg=BG_SURFACE).pack(side=tk.LEFT, fill=tk.Y)
        l1_body = tk.Frame(self.card_level1, bg=BG_SURFACE, padx=18, pady=16)
        l1_body.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        l1_top = tk.Frame(l1_body, bg=BG_SURFACE)
        l1_top.pack(fill=tk.X)

        self.lbl_l1_status = tk.Label(
            l1_top,
            text="AWAITING CAPTURE",
            font=(mono, 22, "bold"),
            fg=TEXT_SECONDARY,
            bg=BG_SURFACE,
        )
        self.lbl_l1_status.pack(side=tk.LEFT)

        self.lbl_l1_session = tk.Label(
            l1_top,
            text="No active session loaded",
            font=(mono, 9),
            fg=TEXT_MUTED,
            bg=BG_SURFACE,
        )
        self.lbl_l1_session.pack(side=tk.RIGHT)

        self.lbl_l1_summary = tk.Label(
            l1_body,
            text="Record a session or investigate your latest capture to see how the game is running.",
            font=(mono, 10),
            fg=TEXT_SECONDARY,
            bg=BG_SURFACE,
            anchor="w",
            justify=tk.LEFT,
            wraplength=760,
        )
        self.lbl_l1_summary.pack(fill=tk.X, pady=(6, 0))
        l1_body.bind(
            "<Configure>",
            lambda e: self.lbl_l1_summary.config(wraplength=max(160, e.width - 36)),
            add="+",
        )

        # ---------------------------------------------------------------------
        # 2. THREE SPACIOUS AT-A-GLANCE STAT CARDS
        # ---------------------------------------------------------------------
        stats_row = tk.Frame(self.tab_overview, bg=BG_PRIMARY)
        stats_row.pack(fill=tk.X, pady=(0, 16))
        self._ov_stats_row = stats_row

        self.card_ov_fps = self._make_hero_metric(stats_row, "TYPICAL FPS", "--", "frame rate", padx=(0, 8))
        self.card_ov_duration = self._make_hero_metric(stats_row, "RECORDING", "--", "duration · frames", padx=(8, 8))
        self.card_ov_clusters = self._make_hero_metric(stats_row, "SEVERE STUTTERS", "0", "none recorded", padx=(8, 0))

        # ---------------------------------------------------------------------
        # 3. MAIN BOTTLENECK CARD (MINECRAFT WATER-RIPPLE BAYER EDGE STRIP)
        # ---------------------------------------------------------------------
        self.card_level2 = tk.Frame(
            self.tab_overview,
            bg=BG_SURFACE,
            highlightthickness=1,
            highlightbackground=OVERWORLD_CRT["border_water"],
        )
        self.card_level2.pack(fill=tk.X, pady=(0, 16))

        DitheredEdgeStrip(self.card_level2, palette="water", width=14, bg=BG_SURFACE).pack(side=tk.LEFT, fill=tk.Y)
        l2_body = tk.Frame(self.card_level2, bg=BG_SURFACE, padx=18, pady=16)
        l2_body.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        l2_hdr = tk.Frame(l2_body, bg=BG_SURFACE)
        l2_hdr.pack(fill=tk.X)

        tk.Label(
            l2_hdr,
            text="MAIN BOTTLENECK",
            font=(mono, 9, "bold"),
            fg=ACCENT_WATER,
            bg=BG_SURFACE,
        ).pack(side=tk.LEFT)

        self.lbl_l2_conf = tk.Label(
            l2_hdr,
            text="",
            font=(mono, 9, "bold"),
            fg=TEXT_MUTED,
            bg=BG_SURFACE,
        )
        self.lbl_l2_conf.pack(side=tk.RIGHT)

        self.lbl_l2_title = tk.Label(
            l2_body,
            text="No bottleneck detected yet",
            font=(mono, 17, "bold"),
            fg=TEXT_PRIMARY,
            bg=BG_SURFACE,
            anchor="w",
        )
        self.lbl_l2_title.pack(fill=tk.X, pady=(6, 2))

        self.lbl_l2_detail = tk.Label(
            l2_body,
            text="Investigate a session to see the top limiter.",
            font=(mono, 10),
            fg=TEXT_SECONDARY,
            bg=BG_SURFACE,
            anchor="w",
            wraplength=760,
            justify=tk.LEFT,
        )
        self.lbl_l2_detail.pack(fill=tk.X, pady=(2, 10))

        self.lbl_l2_fix_label = tk.Label(
            l2_body,
            text="What to try: Run a capture to inspect frame bottlenecks.",
            font=(mono, 10, "bold"),
            fg=COLOR_SUCCESS,
            bg=BG_SURFACE,
            anchor="w",
            justify=tk.LEFT,
            wraplength=760,
        )
        self.lbl_l2_fix_label.pack(fill=tk.X)

        def _wrap_l2(evt):
            wl = max(160, evt.width - 36)
            self.lbl_l2_detail.config(wraplength=wl)
            self.lbl_l2_fix_label.config(wraplength=wl)

        l2_body.bind("<Configure>", _wrap_l2, add="+")

    def _make_hero_metric(self, parent: tk.Frame, title: str, val: str, sub: str, padx=(0, 0)) -> Dict[str, Any]:
        """Create a spacious at-a-glance CRT metric card for the Overview dashboard."""
        mono = getattr(self, 'font_mono', 'Consolas')
        card = tk.Frame(
            parent,
            bg=BG_SURFACE,
            padx=18,
            pady=16,
            highlightthickness=1,
            highlightbackground=BORDER_SUBTLE,
        )
        card.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=padx)

        tk.Label(card, text=title, font=(mono, 9, "bold"), fg=TEXT_MUTED, bg=BG_SURFACE, anchor="w").pack(fill=tk.X)
        v_lbl = tk.Label(card, text=val, font=(mono, 20, "bold"), fg=TEXT_PRIMARY, bg=BG_SURFACE, anchor="w")
        v_lbl.pack(fill=tk.X, pady=(4, 2))
        s_lbl = tk.Label(card, text=sub, font=(mono, 9), fg=TEXT_MUTED, bg=BG_SURFACE, anchor="w")
        s_lbl.pack(fill=tk.X)
        return {'frame': card, 'val': v_lbl, 'sub': s_lbl}

    def _make_compact_metric(self, parent: tk.Frame, title: str, val: str, sub: str) -> Dict[str, Any]:
        mono = getattr(self, 'font_mono', 'Consolas')
        cell = tk.Frame(parent, bg=BG_SURFACE, padx=8, pady=6, highlightthickness=1, highlightbackground=BORDER_SUBTLE)
        cell.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=4)

        t_lbl = tk.Label(cell, text=title, font=(mono, 7, "bold"), fg=TEXT_MUTED, bg=BG_SURFACE, anchor="w")
        t_lbl.pack(fill=tk.X)

        v_lbl = tk.Label(cell, text=val, font=(mono, 11, "bold"), fg=TEXT_PRIMARY, bg=BG_SURFACE, anchor="w")
        v_lbl.pack(fill=tk.X)

        s_lbl = tk.Label(cell, text=sub, font=(mono, 7), fg=TEXT_MUTED, bg=BG_SURFACE, anchor="w")
        s_lbl.pack(fill=tk.X)
        return {'frame': cell, 'val': v_lbl, 'sub': s_lbl}

    # =========================================================================
    # TAB 2: INVESTIGATION VIEW
    # =========================================================================
    def _build_investigate_tab(self):
        mono = getattr(self, 'font_mono', 'Consolas')
        inv_hdr = tk.Frame(self.tab_investigate, bg=BG_PRIMARY)
        inv_hdr.pack(fill=tk.X, pady=(0, 8))

        tk.Label(
            inv_hdr,
            text="Autonomous Performance Investigation",
            font=(mono, 11, "bold"),
            fg=OVERWORLD_CRT["fg_heading"],
            bg=BG_PRIMARY
        ).pack(side=tk.LEFT)

        self.btn_run_inv = tk.Button(
            inv_hdr,
            text="⚡ Run Investigation",
            command=lambda: self._run_investigation(async_ui=True),
            font=(mono, 9, "bold"),
            padx=12,
            pady=4,
            cursor="hand2"
        )
        style_wireframe_button(self.btn_run_inv, variant="water")
        self.btn_run_inv.pack(side=tk.RIGHT)

        # Session Selection Strip
        sel_row = tk.Frame(self.tab_investigate, bg=BG_SURFACE, padx=12, pady=8, highlightthickness=1, highlightbackground=BORDER_SUBTLE)
        sel_row.pack(fill=tk.X, pady=(0, 10))

        tk.Label(
            sel_row,
            text="Session:",
            font=(mono, 9, "bold"),
            fg=TEXT_PRIMARY,
            bg=BG_SURFACE
        ).pack(side=tk.LEFT, padx=(0, 6))

        self.combo_inv_session = ttk.Combobox(sel_row, state="readonly", width=18)
        self.combo_inv_session.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        self.combo_inv_session.bind("<<ComboboxSelected>>", lambda e: self._run_investigation(async_ui=True))

        btn_refresh_s = tk.Button(
            sel_row,
            text="Refresh Sessions",
            command=self._refresh_sessions,
            font=(mono, 8),
            padx=8,
            pady=2,
            cursor="hand2"
        )
        style_wireframe_button(btn_refresh_s, variant="default")
        btn_refresh_s.pack(side=tk.LEFT)

        self.lbl_inv_status = tk.Label(
            sel_row,
            text="",
            font=(mono, 9, "bold"),
            fg=ACCENT_FOCUS,
            bg=BG_SURFACE,
            anchor="w"
        )
        self.lbl_inv_status.pack(side=tk.LEFT, padx=(12, 0), fill=tk.X, expand=True)

        # Executive Metrics Strip
        exec_cards = tk.Frame(self.tab_investigate, bg=BG_PRIMARY)
        exec_cards.pack(fill=tk.X, pady=(0, 10))
        self.card_inv_status = self._make_compact_metric(exec_cards, "Verdict", "AWAITING RUN", "select a capture")
        self.card_inv_tail = self._make_compact_metric(exec_cards, "Recording", "--", "duration · frames")
        self.card_inv_clusters = self._make_compact_metric(exec_cards, "Severe Stutters", "0", "rate / min · worst")
        self.card_inv_primary = self._make_compact_metric(exec_cards, "Performance Bottleneck", "--", "top limiter")

        # Paned Window: Left Report, Right Suspects Sidebar
        inv_paned = ttk.PanedWindow(self.tab_investigate, orient=tk.HORIZONTAL)
        inv_paned.pack(fill=tk.BOTH, expand=True)

        # Left Pane: Structured Narrative Text Box
        top_cards_f = tk.Frame(inv_paned, bg=BG_SURFACE, padx=8, pady=8, highlightthickness=1, highlightbackground=BORDER_SUBTLE)
        inv_paned.add(top_cards_f, weight=3)

        rep_bar = tk.Frame(top_cards_f, bg=BG_SURFACE)
        rep_bar.pack(fill=tk.X, pady=(0, 6))

        tk.Label(
            rep_bar,
            text="Performance Report",
            font=(mono, 8, "bold"),
            fg=TEXT_SECONDARY,
            bg=BG_SURFACE,
        ).pack(side=tk.LEFT)

        self._copy_reset_after_id = None
        self.btn_copy_report = tk.Button(
            rep_bar,
            text="⧉ Copy Report",
            command=self._copy_investigation_report,
            font=(mono, 8, "bold"),
            padx=8,
            pady=2,
            cursor="hand2",
        )
        style_wireframe_button(self.btn_copy_report, variant="default")
        self.btn_copy_report.pack(side=tk.RIGHT)

        rep_wrap = tk.Frame(top_cards_f, bg=BG_SURFACE)
        rep_wrap.pack(fill=tk.BOTH, expand=True)

        self.txt_inv_structured = tk.Text(
            rep_wrap,
            bg=BG_PRIMARY,
            fg=TEXT_PRIMARY,
            font=(mono, 9),
            wrap=tk.WORD,
            relief=tk.FLAT,
            padx=10,
            pady=10,
            insertbackground=ACCENT_PRIMARY,
            selectbackground=ACCENT_PRIMARY,
            selectforeground=contrast_fg_for_bg(ACCENT_PRIMARY),
        )
        self.txt_inv_structured.tag_configure("h1", font=(mono, 10, "bold"), foreground=OVERWORLD_CRT["fg_heading"])
        self.txt_inv_structured.tag_configure("h2", font=(mono, 9, "bold"), foreground=ACCENT_WATER)
        self.txt_inv_structured.tag_configure("h3", font=(mono, 9, "bold"), foreground=TEXT_PRIMARY)
        self.txt_inv_structured.tag_configure("table_hdr", font=(mono, 9, "bold"), foreground=ACCENT_WATER)
        self.txt_inv_structured.tag_configure("table_sep", font=(mono, 9), foreground=TEXT_MUTED)

        inv_rep_vsb = ttk.Scrollbar(rep_wrap, orient=tk.VERTICAL, command=self.txt_inv_structured.yview)
        self.txt_inv_structured.configure(yscrollcommand=inv_rep_vsb.set)
        self.txt_inv_structured.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        inv_rep_vsb.pack(side=tk.RIGHT, fill=tk.Y)

        # Right Pane: Compact Suspects Sidebar
        bottom_f = tk.Frame(inv_paned, bg=BG_SURFACE, padx=8, pady=8, highlightthickness=1, highlightbackground=BORDER_SUBTLE)
        inv_paned.add(bottom_f, weight=2)

        inv_sub_bar = tk.Frame(bottom_f, bg=BG_SURFACE)
        inv_sub_bar.pack(fill=tk.X, pady=(0, 6))

        tk.Label(
            inv_sub_bar,
            text="Suspects (click/hover)",
            font=(mono, 8, "bold"),
            fg=TEXT_SECONDARY,
            bg=BG_SURFACE
        ).pack(side=tk.LEFT)

        btn_restore_s = tk.Button(
            inv_sub_bar,
            text="↺ Restore",
            command=lambda: self._restore_selected_suspect(self.tree_inv_suspects),
            font=(mono, 8),
            padx=8,
            pady=2,
            cursor="hand2"
        )
        style_wireframe_button(btn_restore_s, variant="default")
        btn_restore_s.pack(side=tk.RIGHT, padx=(4, 0))

        btn_ruleout_s = tk.Button(
            inv_sub_bar,
            text="✖ Rule Out",
            command=lambda: self._rule_out_selected_suspect(self.tree_inv_suspects),
            font=(mono, 8, "bold"),
            padx=8,
            pady=2,
            cursor="hand2"
        )
        style_wireframe_button(btn_ruleout_s, variant="default")
        btn_ruleout_s.pack(side=tk.RIGHT)

        tree_wrap = tk.Frame(bottom_f, bg=BG_SURFACE)
        tree_wrap.pack(fill=tk.BOTH, expand=True)

        cols = ("Suspect", "Status", "Finding")
        self.tree_inv_suspects = ttk.Treeview(tree_wrap, columns=cols, show='headings', height=10)
        self.tree_inv_suspects.heading("Suspect", text="Suspect")
        self.tree_inv_suspects.heading("Status", text="Status")
        self.tree_inv_suspects.heading("Finding", text="Finding")
        self.tree_inv_suspects.column("Suspect", width=120, minwidth=65)
        self.tree_inv_suspects.column("Status", width=72, minwidth=55, anchor="center")
        self.tree_inv_suspects.column("Finding", width=140, minwidth=75)
        self.tree_inv_suspects.tag_configure("high", foreground=COLOR_DANGER)
        self.tree_inv_suspects.tag_configure("moderate", foreground=COLOR_WARNING)
        self.tree_inv_suspects.tag_configure("possible", foreground=ACCENT_FOCUS)
        self.tree_inv_suspects.tag_configure("cleared", foreground=TEXT_MUTED)
        self.tree_inv_suspects.tag_configure("ruled_out", foreground=TEXT_MUTED)

        inv_tree_vsb = ttk.Scrollbar(tree_wrap, orient=tk.VERTICAL, command=self.tree_inv_suspects.yview)
        self.tree_inv_suspects.configure(yscrollcommand=inv_tree_vsb.set)
        self.tree_inv_suspects.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        inv_tree_vsb.pack(side=tk.RIGHT, fill=tk.Y)

        self.lbl_inv_suspect_detail = tk.Label(
            bottom_f,
            text="Click or hover a suspect above to see details and fix steps.",
            font=(mono, 8),
            fg=TEXT_SECONDARY,
            bg=BG_PRIMARY,
            anchor="nw",
            justify=tk.LEFT,
            wraplength=360,
            padx=8,
            pady=6,
            highlightthickness=1,
            highlightbackground=BORDER_SUBTLE,
        )
        self.lbl_inv_suspect_detail.pack(fill=tk.X, pady=(6, 0))
        bottom_f.bind(
            "<Configure>",
            lambda e: self.lbl_inv_suspect_detail.config(wraplength=max(120, e.width - 24)),
            add="+",
        )
        self._suspect_tip_win = None
        self._suspect_tip_after = None
        self._suspect_hover_iid = None
        self.tree_inv_suspects.bind("<<TreeviewSelect>>", self._on_inv_suspect_select)
        self.tree_inv_suspects.bind("<Motion>", self._on_inv_suspect_motion)
        self.tree_inv_suspects.bind("<Leave>", lambda _e: self._hide_suspect_tooltip())

    # =========================================================================
    # TAB 3: SESSION HISTORY & FIX VERIFICATION
    # =========================================================================
    def _build_verification_tab(self):
        mono = getattr(self, 'font_mono', 'Consolas')
        v_hdr = tk.Frame(self.tab_verification, bg=BG_PRIMARY)
        v_hdr.pack(fill=tk.X, pady=(0, 8))

        tk.Label(
            v_hdr,
            text="Capture History & Fix Verification (Before vs After)",
            font=(mono, 11, "bold"),
            fg=OVERWORLD_CRT["fg_heading"],
            bg=BG_PRIMARY
        ).pack(side=tk.LEFT)

        btn_rf_rep = tk.Button(
            v_hdr,
            text="Refresh History",
            command=self._refresh_sessions,
            font=(mono, 8),
            padx=8,
            pady=2,
            cursor="hand2"
        )
        style_wireframe_button(btn_rf_rep, variant="default")
        btn_rf_rep.pack(side=tk.RIGHT)

        # Historical Sessions Table
        cols = ("Session Folder", "Mode", "Start Time", "Duration", "Telemetry Samples", "Frame Events")
        self.tree_sessions = ttk.Treeview(self.tab_verification, columns=cols, show='headings', height=6)
        self.tree_sessions.heading("Session Folder", text="Session Name")
        self.tree_sessions.heading("Mode", text="Capture Mode")
        self.tree_sessions.heading("Start Time", text="Timestamp")
        self.tree_sessions.heading("Duration", text="Duration")
        self.tree_sessions.heading("Telemetry Samples", text="Telemetry Samples")
        self.tree_sessions.heading("Frame Events", text="Frame Events")
        self.tree_sessions.column("Session Folder", width=220)
        self.tree_sessions.column("Mode", width=100, anchor="center")
        self.tree_sessions.column("Start Time", width=140, anchor="center")
        self.tree_sessions.column("Duration", width=80, anchor="center")
        self.tree_sessions.column("Telemetry Samples", width=120, anchor="center")
        self.tree_sessions.column("Frame Events", width=100, anchor="center")
        self.tree_sessions.pack(fill=tk.X, pady=(0, 10))
        self.tree_sessions.bind("<Double-1>", lambda e: self._on_session_double_click())

        # Verification Box
        cmp_box = tk.Frame(self.tab_verification, bg=BG_SURFACE, padx=14, pady=10, highlightthickness=1, highlightbackground=BORDER_SUBTLE)
        cmp_box.pack(fill=tk.BOTH, expand=True)

        c_row = tk.Frame(cmp_box, bg=BG_SURFACE)
        c_row.pack(fill=tk.X, pady=(0, 6))

        tk.Label(c_row, text="Before (A):", font=(mono, 9, "bold"), fg=TEXT_PRIMARY, bg=BG_SURFACE).pack(side=tk.LEFT, padx=(0, 4))
        self.combo_cmp_a = ttk.Combobox(c_row, state="readonly", width=16)
        self.combo_cmp_a.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 10))

        tk.Label(c_row, text="After (B):", font=(mono, 9, "bold"), fg=TEXT_PRIMARY, bg=BG_SURFACE).pack(side=tk.LEFT, padx=(0, 4))
        self.combo_cmp_b = ttk.Combobox(c_row, state="readonly", width=16)
        self.combo_cmp_b.pack(side=tk.LEFT, fill=tk.X, expand=True)

        c_act = tk.Frame(cmp_box, bg=BG_SURFACE)
        c_act.pack(fill=tk.X, pady=(0, 8))

        self.btn_run_cmp = tk.Button(
            c_act,
            text="Verify Improvement",
            command=lambda: self._run_comparison(async_ui=True),
            font=(mono, 9, "bold"),
            padx=12,
            pady=3,
            cursor="hand2"
        )
        style_wireframe_button(self.btn_run_cmp, variant="primary")
        self.btn_run_cmp.pack(side=tk.LEFT)

        self.lbl_cmp_status = tk.Label(
            c_act,
            text="",
            font=(mono, 9, "bold"),
            fg=ACCENT_FOCUS,
            bg=BG_SURFACE,
            anchor="w"
        )
        self.lbl_cmp_status.pack(side=tk.LEFT, padx=(10, 0), fill=tk.X, expand=True)

        # Delta Cards Strip
        self.delta_cards_row = tk.Frame(cmp_box, bg=BG_SURFACE)
        self.delta_cards_row.pack(fill=tk.X, pady=(0, 8))
        self.card_cmp_res = self._make_compact_metric(self.delta_cards_row, "Verification Result", "--", "Before vs After")
        self.card_cmp_p99 = self._make_compact_metric(self.delta_cards_row, "p99 Hitch Delta", "--", "stutter tail change")
        self.card_cmp_gpu = self._make_compact_metric(self.delta_cards_row, "GPU 3D Delta", "--", "direct3d load change")
        self.card_cmp_cpu = self._make_compact_metric(self.delta_cards_row, "CPU Delta", "--", "process load change")

        self.txt_cmp_output = tk.Text(
            cmp_box,
            height=8,
            bg=BG_PRIMARY,
            fg=TEXT_PRIMARY,
            font=(mono, 9),
            relief=tk.FLAT,
            insertbackground=ACCENT_PRIMARY,
            selectbackground=ACCENT_PRIMARY,
            selectforeground=contrast_fg_for_bg(ACCENT_PRIMARY),
        )
        self.txt_cmp_output.pack(fill=tk.BOTH, expand=True, pady=4)

    # =========================================================================
    # INVENTORY & PROCESS DISCOVERY
    # =========================================================================
    def _refresh_inventory(self, mc_dir: Optional[str] = None):
        if not mc_dir and getattr(self, 'attached_pid', None):
            mc_dir = ProcessDetector.get_minecraft_dir_for_pid(self.attached_pid)
        if not mc_dir:
            mc_dir = ProcessDetector.get_valinor_minecraft_dir()
        if not mc_dir or not os.path.isdir(mc_dir):
            self.discovered_mods = []
            self.discovered_shaders_info = {}
            self.discovered_instance_cfg = {}
            return

        self.discovered_instance_cfg = InstanceConfigInspector.inspect(mc_dir)
        mods_dir = os.path.join(mc_dir, "mods")
        self.discovered_mods = ModDiscoveryEngine.discover_installed_mods(mods_dir)
        self.discovered_shaders_info = ShaderDiscoveryEngine.discover_shaders(mc_dir)

    def _select_preferred_target(self, procs: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Pick the preferred attachable Minecraft process (Valinor first)."""
        fallback = None
        for p in procs or []:
            if p.get('is_valinor') and p.get('can_attach'):
                return p
            if fallback is None and p.get('can_attach'):
                fallback = p
        return fallback

    def _apply_detected_processes(self, procs: List[Dict[str, Any]], auto_attach: bool = False):
        self.detected_processes = procs or []
        if self.is_monitoring:
            return
        preferred = self._select_preferred_target(self.detected_processes)
        if preferred is not None:
            cls_name = preferred.get('classification', 'Minecraft')
            suffix = "Verified Safe" if preferred.get('is_valinor') else "Ready"
            self.lbl_target_sub.config(text=f"Target: {cls_name} (PID {preferred['pid']}) — {suffix}", fg=COLOR_SUCCESS)
            if preferred.get('minecraft_dir'):
                self._refresh_inventory(preferred['minecraft_dir'])
            if auto_attach:
                self._attach_to_target(preferred, silent=True)
        elif self.detected_processes:
            first = self.detected_processes[0]
            if first.get('is_valior_old'):
                self.lbl_target_sub.config(text="REJECTED: Valior Old detected. Forbidden from profiling.", fg=COLOR_DANGER)
            else:
                self.lbl_target_sub.config(text=f"Waiting for attachable Minecraft ({first.get('classification', 'Process')} skipped)", fg=COLOR_WARNING)
        else:
            self.lbl_target_sub.config(text="Automatically connects when Minecraft is running", fg=TEXT_MUTED)

    def _refresh_processes(self, auto_attach: bool = False):
        self._apply_detected_processes(ProcessDetector.get_minecraft_processes(), auto_attach=auto_attach)

    def _reset_live_telemetry_ui(self):
        """Clears live telemetry buffers to avoid stale state across detach/re-attach."""
        self.recent_samples.clear()
        self.detected_spikes.clear()
        default_ms = float((getattr(self, 'display_info', None) or {}).get('frame_budget_ms', TIMELINE_DEFAULT_MEDIAN_MS))
        self.frame_history = deque([default_ms] * 60, maxlen=60)

    def _attach_to_target(self, target: Dict[str, Any], silent: bool = True) -> bool:
        if not target or not target.get('can_attach'):
            if not silent:
                cls = target.get('classification') if target else 'Unknown'
                messagebox.showerror("Safety Rule Violation", f"Cannot attach: Instance is classified as {cls} and is restricted from profiling.")
            return False
        try:
            self._reset_live_telemetry_ui()
            self.collector = TelemetryCollector(target['pid'], RAW_TELEMETRY_DIR)
            self.attached_pid = target['pid']
            self.attached_instance_info = dict(target)
            if target.get('minecraft_dir'):
                self._refresh_inventory(target['minecraft_dir'])
            else:
                self._refresh_inventory()
            self.is_monitoring = True
            cls_name = target.get('classification', 'Minecraft')
            self.lbl_conn_status.config(text=f"● Connected (PID {self.attached_pid})", fg=COLOR_SUCCESS)
            self.lbl_target_sub.config(text=f"Connected to {cls_name} (PID {self.attached_pid})", fg=COLOR_SUCCESS)
            if hasattr(self, 'lbl_cap_status') and not self.is_capturing:
                self.lbl_cap_status.config(text="Connected — ready to capture", fg=TEXT_SECONDARY)
            return True
        except Exception as e:
            self.collector = None
            self.is_monitoring = False
            self.attached_pid = None
            self.attached_instance_info = {}
            if not silent:
                messagebox.showerror("Attach Error", f"Failed to attach externally: {e}")
            elif hasattr(self, 'lbl_target_sub'):
                self.lbl_target_sub.config(text="Waiting for Minecraft attach permission...", fg=COLOR_WARNING)
            return False

    def _toggle_attach(self):
        if self.collector and self.is_monitoring:
            if self.is_capturing and not getattr(self, '_is_stopping_capture', False):
                self._toggle_capture("Deep")
            try:
                self.collector.stop()
            except Exception:
                pass
            finally:
                self.collector = None
                self.is_monitoring = False
                self.attached_pid = None
                self.attached_instance_info = {}
                self.lbl_conn_status.config(text="● Waiting for Minecraft...", fg=TEXT_MUTED)
                self._reset_live_telemetry_ui()
                self.lbl_target_sub.config(text="Automatically connects when Minecraft is running", fg=TEXT_MUTED)
                if hasattr(self, 'lbl_cap_status') and not self.is_capturing:
                    self.lbl_cap_status.config(text="Disconnected", fg=TEXT_MUTED)
            return

        target = self._select_preferred_target(self.detected_processes)
        if not target:
            self._refresh_processes(auto_attach=False)
            target = self._select_preferred_target(self.detected_processes)
        if not target:
            messagebox.showinfo("Waiting for Minecraft", "No running Minecraft process detected yet.")
            return
        self._attach_to_target(target, silent=False)

    def _set_capture_button(
        self,
        text: str,
        bg: str = OVERWORLD_CRT["bg_btn_primary"],
        fg: str = OVERWORLD_CRT["fg_heading"],
        state: str = tk.NORMAL,
        variant: Optional[str] = None,
    ):
        """Update the unified Capture button (plus test mock aliases if overridden)."""
        if variant is None:
            if state == tk.DISABLED:
                variant = "default"
            elif text == "Stop Capture":
                variant = "danger"
            else:
                variant = "primary"
        seen = set()
        for attr in ('btn_capture', 'btn_deep_cap', 'btn_start_cap'):
            btn = getattr(self, attr, None)
            if btn is None or id(btn) in seen:
                continue
            seen.add(id(btn))
            try:
                if isinstance(btn, tk.Button):
                    apply_wireframe_variant(btn, variant=variant, enabled=(state != tk.DISABLED))
                    btn.config(text=text)
                else:
                    btn.config(text=text, bg=bg, fg=fg, state=state)
            except Exception:
                pass

    def _set_activity_mode(self, mode: str):
        bar = getattr(self, 'dither_activity_bar', None)
        if bar is not None and hasattr(bar, 'set_mode'):
            try:
                bar.set_mode(mode)
            except Exception:
                pass
        amb = getattr(self, 'ambient_backdrop', None)
        if amb is not None and hasattr(amb, 'set_paused'):
            try:
                amb.set_paused(mode == "capturing")
            except Exception:
                pass

    # =========================================================================
    # CAPTURE & RECORDING HANDLERS
    # =========================================================================
    def _toggle_capture(self, mode: str = "Deep", async_stop: bool = False, async_start: bool = False):
        if not self.collector:
            self._refresh_processes(auto_attach=True)
        if not self.collector:
            messagebox.showinfo("Waiting for Minecraft", "Launch Minecraft first — Valinor Diagnostics will connect automatically.")
            return

        if getattr(self, '_is_stopping_capture', False) or getattr(self, '_is_starting_capture', False):
            return

        # Always capture with full Deep diagnostics, JFR, and ETW enabled
        mode = "Deep"

        if not self.is_capturing:
            if async_stop and getattr(self, 'is_elevated', False):
                fw = getattr(self.collector, 'frame_worker', None)
                if fw is not None and hasattr(fw, 'presentmon_path'):
                    conflict = PresentMonFrameWorker.detect_conflicting_graphics_etw()
                    if conflict and conflict.get('running'):
                        approve = messagebox.askyesno(
                            "Blocking Windows ETW Session Detected",
                            "Windows Xbox Game Bar's 'GraphicsPerfMonitorSession' is active and can block PresentMon from receiving Minecraft frames (causing 0 Frames).\n\nStop 'GraphicsPerfMonitorSession' now before starting capture?"
                        )
                        if approve:
                            ok_stop, msg_stop = PresentMonFrameWorker.stop_conflicting_graphics_etw()
                            if ok_stop:
                                try:
                                    if getattr(fw, 'stats', {}).get('valid_frame_events', 0) == 0:
                                        fw.stop()
                                        pm_path = getattr(fw, 'presentmon_path', None)
                                        self.collector.frame_worker = PresentMonFrameWorker(self.attached_pid, presentmon_path=pm_path)
                                        self.collector.frame_worker.start()
                                except Exception:
                                    pass
                            else:
                                messagebox.showwarning("ETW Cleanup Failed", f"Could not stop GraphicsPerfMonitorSession:\n{msg_stop}")

            self.capture_mode = mode
            # Re-read live config files from disk before every capture so in-game / external
            # changes (options.txt VSync/FPS, paramax.json, iris.properties, shader configs) are fresh.
            try:
                self._refresh_inventory()
            except Exception:
                pass
            inst_info = getattr(self, 'attached_instance_info', {}) or {}
            inst_cfg = getattr(self, 'discovered_instance_cfg', {}) or {}
            disp_info = getattr(self, 'display_info', {'resolution': '1920x1080'}) or {'resolution': '1920x1080'}
            active_pack = self.discovered_shaders_info.get('active_shaderpack', 'None')
            resolution = (
                inst_cfg.get('resolution')
                or inst_info.get('launch_resolution')
                or disp_info.get('resolution', '1920x1080')
            )
            instance_name = inst_info.get('classification') or (
                'Valinor' if inst_info.get('is_valinor') else 'Minecraft Client'
            )
            mc_version = inst_info.get('minecraft_version') or 'UNKNOWN'
            meta = {
                'instance_name': instance_name,
                'target_pid': self.attached_pid,
                'minecraft_version': mc_version,
                'loader': inst_info.get('loader') or 'unknown',
                'resolution': resolution,
                'shaders': active_pack,
                'shader_count': len(self.discovered_shaders_info.get('shaderpacks', [])),
                'shader_loader': self.discovered_shaders_info.get('shader_loader'),
                'active_shader_config': self.discovered_shaders_info.get('active_shader_config', {}),
                'game_options': inst_cfg.get('game_options', {}),
                'mod_configs': inst_cfg.get('mod_configs', {}),
                'discovered_mods_count': len(self.discovered_mods),
                'mode': 'Deep',
                'jfr_profile': 'lightweight',
                'etw_enabled': True,
            }

            def _finalize_start(session_dir: Optional[str], start_err: Optional[Exception]):
                self._is_starting_capture = False
                try:
                    self.root.config(cursor="")
                except Exception:
                    pass
                if start_err is not None:
                    self._set_capture_button("Capture", state=tk.NORMAL, variant="primary")
                    self._set_activity_mode("idle")
                    self.lbl_cap_status.config(text="Capture failed to start", fg=COLOR_DANGER)
                    messagebox.showerror("Start Capture Error", f"Failed to start capture:\n{start_err}")
                    return
                self.is_capturing = True
                self.capture_start_time = time.time()
                self._set_capture_button("Stop Capture", bg=COLOR_DANGER, fg="#ffffff", state=tk.NORMAL, variant="danger")
                self._set_activity_mode("capturing")

                prereq_warnings = []
                pm_info = getattr(self, 'presentmon_info', None) or PresentMonDiscovery.find_executable()
                pm_found = (pm_info.get('status') == 'PRESENTMON_FOUND')
                if not pm_found:
                    prereq_warnings.append("PresentMon binary missing (no ETW frame timing)")
                elif not getattr(self, 'is_elevated', False):
                    prereq_warnings.append("Admin elevation needed for PresentMon ETW frames")
                jcmd_ok = bool(find_jdk_tool("jcmd.exe", target_pid=self.attached_pid))
                jfr_ok = bool(find_jdk_tool("jfr.exe", target_pid=self.attached_pid))
                if not (jcmd_ok and jfr_ok):
                    prereq_warnings.append("JDK jcmd/jfr not found (JFR stacks unavailable)")

                sess_base = os.path.basename(session_dir) if session_dir else "active_session"
                if prereq_warnings:
                    self.lbl_cap_status.config(
                        text=f"Recording ({sess_base}) — ⚠ {'; '.join(prereq_warnings)}",
                        fg=COLOR_WARNING
                    )
                else:
                    self.lbl_cap_status.config(text=f"Recording in: {sess_base}", fg=TEXT_SECONDARY)

            if not async_start:
                try:
                    s_dir = self.collector.start_capture(mode, meta)
                    _finalize_start(s_dir, None)
                except Exception as e:
                    _finalize_start(None, e)
                return

            self._is_starting_capture = True
            self._set_capture_button("⏳ Starting Capture...", bg=BG_ELEVATED, fg=TEXT_MUTED, state=tk.DISABLED)
            self.lbl_cap_status.config(text="⏳ Starting capture (arming PresentMon, JFR & ETW)...", fg=ACCENT_FOCUS)
            try:
                self.root.config(cursor="watch")
                self.root.update_idletasks()
            except Exception:
                pass

            start_state = {'done': False, 'session_dir': None, 'err': None}

            def _start_worker():
                try:
                    start_state['session_dir'] = self.collector.start_capture(mode, meta)
                except Exception as e:
                    start_state['err'] = e
                finally:
                    start_state['done'] = True

            threading.Thread(target=_start_worker, name="ValinorStartCaptureWorker", daemon=True).start()

            def _poll_start():
                if not start_state['done']:
                    try:
                        self.root.after(60, _poll_start)
                    except Exception:
                        pass
                    return
                _finalize_start(start_state['session_dir'], start_state['err'])

            self.root.after(60, _poll_start)
            return
        else:
            self._is_stopping_capture = True
            stop_start_mono = time.monotonic()
            self._set_capture_button("⏳ Saving Capture...", bg=BG_ELEVATED, fg=TEXT_MUTED, state=tk.DISABLED)

            def _set_saving_ui(elapsed_s: float):
                try:
                    self.lbl_cap_status.config(
                        text=f"⏳ Saving capture ({elapsed_s:.1f}s) — flushing telemetry, JFR & metadata...",
                        fg=ACCENT_FOCUS,
                    )
                except Exception:
                    pass

            _set_saving_ui(0.0)
            try:
                self.root.config(cursor="watch")
                self.root.update_idletasks()
            except Exception:
                pass

            if not async_stop:
                saved_dir = None
                stop_err = None
                try:
                    saved_dir = self.collector.stop_capture()
                except Exception as e:
                    stop_err = e
                self._finalize_capture_stop(saved_dir, stop_err)
                return

            state = {'done': False, 'saved_dir': None, 'err': None}

            def _stop_worker():
                try:
                    state['saved_dir'] = self.collector.stop_capture()
                except Exception as e:
                    state['err'] = e
                finally:
                    state['done'] = True

            worker = threading.Thread(target=_stop_worker, name="ValinorStopCaptureWorker", daemon=True)
            worker.start()

            def _poll_stop():
                if not state['done']:
                    _set_saving_ui(time.monotonic() - stop_start_mono)
                    try:
                        self.root.after(80, _poll_stop)
                    except Exception:
                        pass
                    return
                self._finalize_capture_stop(state['saved_dir'], state['err'])

            try:
                self.root.after(80, _poll_stop)
            except Exception:
                worker.join(timeout=30.0)
                self._finalize_capture_stop(state['saved_dir'], state['err'])

    def _finalize_capture_stop(self, saved_dir: Optional[str], stop_err: Optional[Exception]):
        self._is_stopping_capture = False
        self.is_capturing = False
        try:
            self.root.config(cursor="")
        except Exception:
            pass
        self._set_capture_button("Capture", state=tk.NORMAL, variant="primary")
        self._set_activity_mode("idle")

        if stop_err is not None:
            messagebox.showerror("Stop Capture Error", f"Failed cleanly stopping capture:\n{stop_err}")
        if not saved_dir:
            self.lbl_cap_status.config(text="Capture stopped (no session directory returned)", fg=COLOR_WARNING)
            return
        saved_name = os.path.basename(saved_dir)
        self._refresh_sessions(select_session=saved_name)
        session_meta = getattr(self.collector, 'session_meta', {}) or {}
        integrity = session_meta.get('capture_integrity', 'UNKNOWN')
        pm_err = (session_meta.get('frame_provider_stats') or {}).get('last_provider_error')
        jfr_status = session_meta.get('jfr_status') or {}
        if integrity == 'NO_FRAMES':
            self.lbl_cap_status.config(
                text=f"Capture saved (NO FRAME DATA OBSERVED): {saved_name}",
                fg=COLOR_WARNING
            )
            extra_err = f"\nPresentMon diagnostic: {pm_err}" if pm_err else ""
            zf_reason = session_meta.get('zero_frame_reason')
            guidance = f"\n\nDiagnosis & Fix:\n{zf_reason}" if zf_reason else ""
            messagebox.showwarning(
                "Capture Saved (No Frame Data)",
                f"Capture saved to:\n{saved_dir}\n\nNotice: Subsystem telemetry was recorded, but 0 Presentation events were observed by PresentMon during this window.{extra_err}{guidance}"
            )
        elif integrity == 'INCOMPLETE':
            acct = session_meta.get('frame_stream_accounting') or {}
            first_err = acct.get('first_write_error') or 'reconciliation mismatch'
            self.lbl_cap_status.config(
                text=f"Capture saved (INCOMPLETE: {first_err}): {saved_name}",
                fg=COLOR_DANGER
            )
            messagebox.showwarning(
                "Capture Saved (Incomplete Frame Stream)",
                f"Capture saved to:\n{saved_dir}\n\nWarning: Frame stream integrity is INCOMPLETE ({first_err})."
            )
        elif str(self.capture_mode).lower() == "deep" and (
            not jfr_status.get('started') or
            not jfr_status.get('file_present') or
            not jfr_status.get('file_nonempty', True) or
            (jfr_status.get('parsed') is False)
        ):
            err = (
                jfr_status.get('start_error') or
                jfr_status.get('stop_error') or
                ("empty .jfr recording file" if jfr_status.get('file_present') and not jfr_status.get('file_nonempty') else None) or
                ("unparseable or corrupt .jfr file" if jfr_status.get('file_nonempty') and jfr_status.get('parsed') is False else None) or
                'Flight recording was not captured'
            )
            self.lbl_cap_status.config(
                text=f"Deep capture saved with JFR WARNING: {saved_name}",
                fg=COLOR_WARNING
            )
            messagebox.showwarning(
                "Deep Capture Notice (JFR Incomplete)",
                f"Capture saved to:\n{saved_dir}\n\nWarning: Subsystem telemetry and PresentMon frame events were saved, but Java Flight Recorder (JFR) failed.\n\nDetail: {err}\n\nExternal frame timing is preserved, but JVM thread stacks and pause events were not recorded."
            )
        elif integrity == 'PROBE_FALLBACK':
            probe_n = session_meta.get('probe_frame_count', 0)
            self.lbl_cap_status.config(
                text=f"Capture saved & selected ({probe_n} probe frames): {saved_name}",
                fg=COLOR_SUCCESS
            )
            messagebox.showinfo(
                "Capture Saved",
                f"Capture saved cleanly to:\n{saved_dir}\n\nCaptured {probe_n} frames via in-game valinor-probe."
            )
        else:
            self.lbl_cap_status.config(text=f"Capture saved & selected: {saved_name}", fg=COLOR_SUCCESS)
            messagebox.showinfo("Capture Saved", f"Capture saved cleanly to:\n{saved_dir}")

    # =========================================================================
    # LIVE TELEMETRY UPDATE LOOP
    # =========================================================================
    def _schedule_update(self):
        if self.collector and self.is_monitoring:
            try:
                data = self.collector.sample()
                if data:
                    self._update_live_ui(data)
            except Exception:
                pass
        elif (
            not self.is_monitoring
            and not getattr(self, '_is_auto_scanning', False)
            and (time.monotonic() - getattr(self, '_last_auto_scan_mono', 0.0)) >= 3.0
        ):
            self._last_auto_scan_mono = time.monotonic()
            self._is_auto_scanning = True

            def _scan_worker():
                procs = []
                try:
                    procs = ProcessDetector.get_minecraft_processes()
                except Exception:
                    procs = []

                def _apply_on_ui():
                    self._is_auto_scanning = False
                    try:
                        self._apply_detected_processes(procs, auto_attach=True)
                    except Exception:
                        pass

                try:
                    self.root.after(0, _apply_on_ui)
                except Exception:
                    self._is_auto_scanning = False

            threading.Thread(target=_scan_worker, name="ValinorAutoAttachScanner", daemon=True).start()
        interval_ms = UI_POLL_INTERVAL_CAPTURING_MS if self.is_capturing else UI_POLL_INTERVAL_MS
        self.root.after(interval_ms, self._schedule_update)

    def _update_live_ui(self, data: Dict[str, Any]):
        if not self.collector or not self.is_monitoring:
            return

        if not data.get('alive', False):
            was_capturing = self.is_capturing
            saved_dir = getattr(self.collector, 'capture_dir', None) if self.collector else None
            self.lbl_conn_status.config(text="● Waiting for Minecraft...", fg=TEXT_MUTED)
            try:
                if self.collector:
                    self.collector.stop()
            except Exception:
                pass
            finally:
                self.collector = None
                self.attached_pid = None
                self.attached_instance_info = {}
                self.is_monitoring = False
                self.is_capturing = False
                self._set_capture_button("Capture", state=tk.NORMAL, variant="primary")
                self._set_activity_mode("idle")
                if hasattr(self, 'lbl_target_sub'):
                    self.lbl_target_sub.config(text="Minecraft closed — waiting for next launch...", fg=TEXT_MUTED)
                self._reset_live_telemetry_ui()
                if was_capturing and hasattr(self, 'tree_sessions'):
                    try:
                        sel_name = os.path.basename(saved_dir) if saved_dir else None
                        self._refresh_sessions(select_session=sel_name)
                    except Exception:
                        pass
            return

        cur_seq = data.get('seq')
        same_seq = cur_seq is not None and cur_seq == getattr(self, '_last_ui_seq', None)
        if not same_seq:
            self._last_ui_seq = cur_seq
            self.recent_samples.append(data)

        try:
            is_unfocused = bool(self.is_capturing and self.root.focus_displayof() is None)
        except Exception:
            is_unfocused = False

        # Update Frame Distribution & Stutters in Timeline Tab
        frames_snap = data.get('frames') or {}
        f_dist = frames_snap.get('distribution') or {}
        f_qual = frames_snap.get('quality', 'UNKNOWN')
        f_src = frames_snap.get('source', 'None')
        f_stats = frames_snap.get('stats') or {}
        last_pm_err = f_stats.get('last_provider_error')
        cap_health = frames_snap.get('capture_health', 'IDLE_MONITORING')

        if self.is_capturing and not getattr(self, '_is_stopping_capture', False):
            if cap_health == 'NO_FRAME_DATA_WARNING':
                col_pid = getattr(self.collector, 'pid', None)
                probe_path = (
                    os.path.join(tempfile.gettempdir(), f"valinor_probe_{col_pid}.jsonl")
                    if col_pid else None
                )
                probe_active = bool(probe_path and os.path.isfile(probe_path) and os.path.getsize(probe_path) > 0)
                if probe_active:
                    self.lbl_cap_status.config(
                        text="Recording active (capturing frames via in-game valinor-probe)",
                        fg=COLOR_SUCCESS
                    )
                else:
                    warn_detail = f" ({last_pm_err})" if last_pm_err else " — PresentMon awaiting OpenGL flip; in-game valinor-probe will supply frame data automatically"
                    self.lbl_cap_status.config(
                        text=f"⚠ Recording active, 0 PresentMon frames observed{warn_detail}",
                        fg=COLOR_WARNING
                    )
            elif cap_health == 'WORKER_DEAD_DURING_CAPTURE':
                err_detail = f": {last_pm_err}" if last_pm_err else ""
                self.lbl_cap_status.config(
                    text=f"⚠ PresentMon worker terminated unexpectedly during capture{err_detail}",
                    fg=COLOR_DANGER
                )

        if is_unfocused:
            # Player is actively playing Minecraft in foreground: avoid Tkinter work
            return

    # =========================================================================
    # AUTONOMOUS INVESTIGATION FLOW & RENDERING
    # =========================================================================
    def _trigger_overview_investigation(self, async_ui: bool = False):
        self.notebook.select(self.tab_investigate)
        self._run_investigation(async_ui=async_ui)

    @staticmethod
    def _fmt_ms(val: Any) -> str:
        return f"{float(val):.1f} ms" if isinstance(val, (int, float)) else "N/A"

    def _run_investigation(self, async_ui: bool = False):
        s_name = self.combo_inv_session.get()
        if not s_name and hasattr(self, 'combo_cmp_a'):
            s_name = self.combo_cmp_a.get()
        if not s_name:
            messagebox.showinfo("Select Session", "Please select a session directory to investigate.")
            return

        s_path = os.path.join(RAW_TELEMETRY_DIR, s_name)
        if not os.path.isdir(s_path):
            s_path = os.path.join(REPORTS_DIR, s_name)
        if not os.path.isdir(s_path):
            messagebox.showwarning("Not Found", f"Session folder '{s_name}' not found on disk.")
            return

        if getattr(self, '_is_investigating', False):
            return
        self._is_investigating = True
        inv_start_mono = time.monotonic()
        self._set_activity_mode("investigating")

        btn_inv = getattr(self, 'btn_run_inv', None)
        if btn_inv is not None:
            try:
                btn_inv.config(state=tk.DISABLED, text="⏳ Running Investigation...")
            except Exception:
                pass
        combo_inv = getattr(self, 'combo_inv_session', None)
        if combo_inv is not None:
            try:
                combo_inv.config(state="disabled")
            except Exception:
                pass

        def _set_busy_ui(elapsed_s: float):
            lbl_inv = getattr(self, 'lbl_inv_status', None)
            if lbl_inv is not None:
                try:
                    lbl_inv.config(
                        text=f"⏳ Running investigation ({elapsed_s:.1f}s) — parsing telemetry & JFR...",
                        fg=ACCENT_FOCUS,
                    )
                except Exception:
                    pass

        _set_busy_ui(0.0)
        card_status = getattr(self, 'card_inv_status', None)
        if isinstance(card_status, dict):
            try:
                card_status['val'].config(text="RUNNING...", fg=ACCENT_FOCUS)
                card_status['sub'].config(text=f"Analyzing {s_name}...")
            except Exception:
                pass
        for attr, kwargs in (
            ('lbl_l1_status', {'text': "INVESTIGATING...", 'fg': ACCENT_FOCUS}),
            ('lbl_l1_summary', {'text': f"Running performance investigation on '{s_name}' in background... please wait."}),
        ):
            lbl = getattr(self, attr, None)
            if lbl is not None:
                try:
                    lbl.config(**kwargs)
                except Exception:
                    pass
        txt_inv = getattr(self, 'txt_inv_structured', None)
        if txt_inv is not None:
            try:
                txt_inv.delete("1.0", tk.END)
                txt_inv.insert(
                    tk.END,
                    f"⏳ Running Autonomous Performance Investigation for '{s_name}'...\n\n"
                    "• Reading PresentMon frame events & 1.0 Hz telemetry\n"
                    "• Parsing & correlating Java Flight Recorder (.jfr) events (if present)\n"
                    "• Evaluating suspects and generating report\n\n"
                    "The UI remains responsive while analysis runs in the background.",
                )
            except Exception:
                pass
        try:
            self.root.config(cursor="watch")
            self.root.update_idletasks()
        except Exception:
            pass

        def _finish_inv(report: Optional[AutonomousInvestigationReport], err: Optional[Exception]):
            self._is_investigating = False
            self._set_activity_mode("capturing" if self.is_capturing else "idle")
            elapsed_s = time.monotonic() - inv_start_mono
            try:
                self.root.config(cursor="")
            except Exception:
                pass
            if btn_inv is not None:
                try:
                    btn_inv.config(state=tk.NORMAL, text="⚡ Run Investigation")
                except Exception:
                    pass
            if combo_inv is not None:
                try:
                    combo_inv.config(state="readonly")
                except Exception:
                    pass
            lbl_inv = getattr(self, 'lbl_inv_status', None)
            if err is not None:
                if lbl_inv is not None:
                    try:
                        lbl_inv.config(text=f"✖ Investigation failed ({elapsed_s:.1f}s)", fg=COLOR_DANGER)
                    except Exception:
                        pass
                messagebox.showerror("Investigation Error", f"Error analyzing session: {err}")
                return
            if lbl_inv is not None:
                try:
                    lbl_inv.config(text=f"✔ Completed in {elapsed_s:.1f}s", fg=COLOR_SUCCESS)
                except Exception:
                    pass
            if report is not None:
                self.current_report = report
                self._render_investigation_results(report)

        if not async_ui:
            rep = None
            inv_err = None
            try:
                rep = AutonomousPerformanceInvestigator.investigate_session(s_path)
            except Exception as e:
                inv_err = e
            _finish_inv(rep, inv_err)
            return

        state = {'done': False, 'report': None, 'err': None}

        def _inv_worker():
            try:
                state['report'] = AutonomousPerformanceInvestigator.investigate_session(s_path)
            except Exception as e:
                state['err'] = e
            finally:
                state['done'] = True

        worker = threading.Thread(target=_inv_worker, name="ValinorInvestigateWorker", daemon=True)
        worker.start()

        def _poll_inv():
            if not state['done']:
                _set_busy_ui(time.monotonic() - inv_start_mono)
                try:
                    self.root.after(80, _poll_inv)
                except Exception:
                    pass
                return
            _finish_inv(state['report'], state['err'])

        try:
            self.root.after(80, _poll_inv)
        except Exception:
            worker.join(timeout=60.0)
            _finish_inv(state['report'], state['err'])

    def _render_investigation_results(self, report: AutonomousInvestigationReport):
        # ---------------------------------------------------------------------
        # SHARED SUMMARY COMPUTATION (USED BY BOTH OVERVIEW AND INVESTIGATE)
        # ---------------------------------------------------------------------
        status_colors = {
            "SMOOTH_PERFORMANCE": COLOR_SUCCESS,
            "MINOR_ANOMALIES": ACCENT_FOCUS,
            "DEGRADATION_DETECTED": COLOR_WARNING,
            "SEVERE_HITCHING": COLOR_DANGER,
            "INSUFFICIENT_DATA": TEXT_MUTED,
            "NO_FRAME_DATA": COLOR_WARNING
        }
        overall_status = getattr(report, 'overall_status', None) or "INSUFFICIENT_DATA"
        status_col = status_colors.get(overall_status, TEXT_PRIMARY)
        friendly_verdict = {
            "SMOOTH_PERFORMANCE": "SMOOTH",
            "CLEAN_PERFORMANCE": "SMOOTH",
            "SEVERE_HITCHING": "HITCHY",
            "NO_FRAME_DATA": "NO FRAME DATA",
        }.get(overall_status, overall_status.replace("_", " "))

        sess_id = getattr(report, 'session_id', 'UNKNOWN')
        env_sum = getattr(report, 'environment_summary', None) or {}
        mc_ver = env_sum.get('minecraft_version')
        loader = env_sum.get('loader')
        env_tag = ""
        if mc_ver and str(mc_ver).upper() != "UNKNOWN":
            env_tag = f" | MC {mc_ver}" + (f" ({loader})" if loader and str(loader).lower() != "unknown" else "")

        discovery = getattr(report, 'discovery', None) or {}
        top_suspects = getattr(report, 'top_suspects_and_fixes', None) or []
        overall_summary = getattr(report, 'overall_summary', None)
        ruled_out_list = discovery.get('ruled_out_issues') or []
        ruled_out_count = len(ruled_out_list)
        prim_issue = discovery.get('primary_issue')
        hyp = getattr(report, 'primary_hypothesis', None)
        clusters = getattr(report, 'hitch_clusters', None) or []

        p50_val = getattr(report, 'p50_ms', None)
        has_valid_fps = overall_status != "NO_FRAME_DATA" and p50_val and float(p50_val) > 0.0
        if has_valid_fps:
            fps_int = int(round(1000.0 / float(p50_val)))
            fps_headline = f"~{fps_int} FPS"
            fps_sub = f"~{fps_int} FPS typical"
            fps_ms_sub = f"{float(p50_val):.1f} ms/frame"
        else:
            fps_headline = "N/A"
            fps_sub = "no frame timing"
            fps_ms_sub = "no frame timing"

        ea_dict = getattr(report, 'enhanced_analysis', None) or {}
        ps_dict = ea_dict.get('probe_summary') if isinstance(ea_dict, dict) else None
        dur_s = None
        if isinstance(ps_dict, dict) and ps_dict.get('duration_s'):
            dur_s = float(ps_dict['duration_s'])
        else:
            try:
                sel_sess = self.combo_inv_session.get().strip() if hasattr(self, 'combo_inv_session') else ""
                if sel_sess:
                    meta_p = os.path.join(RAW_TELEMETRY_DIR, sel_sess, "metadata.json")
                    if os.path.isfile(meta_p):
                        with open(meta_p, "r", encoding="utf-8") as mf:
                            dur_s = json.load(mf).get("duration_seconds")
            except Exception:
                pass
        if not dur_s:
            segs = getattr(report, 'context_segments', None) or []
            if segs:
                try:
                    t_min = min(float(getattr(s, 'start_time', 0.0)) for s in segs)
                    t_max = max(float(getattr(s, 'end_time', 0.0)) for s in segs)
                    if t_max > t_min:
                        dur_s = t_max - t_min
                except Exception:
                    pass
        dur_short = format_duration_short(dur_s)
        analyzed_cnt = int(getattr(report, 'gameplay_frames_analyzed', 0) or getattr(report, 'total_frames_observed', 0) or 0)
        frames_sub = f"{analyzed_cnt} frames" if analyzed_cnt else "no frames"

        stutter_cnt = len(clusters)
        if stutter_cnt == 0:
            stutter_sub = "none recorded"
        else:
            max_h_ms = float(getattr(report, 'max_hitch_ms', 0.0) or 0.0)
            if dur_s and float(dur_s) > 0.0:
                per_min = stutter_cnt / (float(dur_s) / 60.0)
                stutter_sub = f"~{per_min:.1f}/min · worst {max_h_ms:.0f} ms"
            else:
                stutter_sub = f"worst {max_h_ms:.0f} ms"

        bn_title, bn_sub = pick_primary_bottleneck(top_suspects, hyp=hyp, overall_status=overall_status)

        # ---------------------------------------------------------------------
        # TAB 1 OVERVIEW: CALM AT-A-GLANCE DASHBOARD
        # ---------------------------------------------------------------------
        self.lbl_l1_status.config(text=friendly_verdict, fg=status_col)
        self.lbl_l1_session.config(text=f"{sess_id}{env_tag}")

        ro_suffix = f" · {ruled_out_count} ruled out" if ruled_out_count > 0 else ""
        if overall_status == "NO_FRAME_DATA":
            summary_text = overall_summary or "No saved PresentMon presentation events found in this session directory."
        elif has_valid_fps:
            stutter_phrase = (
                "no severe stutters"
                if stutter_cnt == 0
                else f"{stutter_cnt} severe stutter{'s' if stutter_cnt != 1 else ''}"
            )
            summary_text = f"{fps_sub} · {stutter_phrase}{ro_suffix}"
        else:
            summary_text = f"{overall_summary or 'Insufficient frame data captured.'}{ro_suffix}"
        self.lbl_l1_summary.config(text=summary_text)

        self.card_ov_fps['val'].config(text=fps_headline, fg=status_col if overall_status == "SMOOTH_PERFORMANCE" else TEXT_PRIMARY)
        self.card_ov_fps['sub'].config(text=fps_ms_sub)
        self.card_ov_duration['val'].config(text=dur_short)
        self.card_ov_duration['sub'].config(text=frames_sub)
        self.card_ov_clusters['val'].config(
            text=f"{stutter_cnt}",
            fg=COLOR_DANGER if stutter_cnt > 0 else TEXT_PRIMARY,
        )
        self.card_ov_clusters['sub'].config(text=stutter_sub)

        self._current_primary_issue = prim_issue
        self.lbl_l2_title.config(text=bn_title)
        if prim_issue:
            sev = str(prim_issue.get('severity') or prim_issue.get('confidence') or '').upper()
            sev_col = COLOR_DANGER if sev in ("HIGH", "CRITICAL") else (COLOR_WARNING if sev == "MODERATE" else TEXT_MUTED)
            self.lbl_l2_conf.config(text=sev if sev in ("HIGH", "MODERATE", "MEDIUM", "LOW") else "", fg=sev_col)
            self.lbl_l2_detail.config(text=bn_sub or "Primary bottleneck isolated from capture data.")
            fix_text = prim_issue.get('recommended_fix') or 'Open Investigate for details.'
            self.lbl_l2_fix_label.config(text=f"What to try: {fix_text}", fg=COLOR_SUCCESS)
        elif hyp is not None:
            self.lbl_l2_conf.config(text="")
            self.lbl_l2_detail.config(text=bn_sub or overall_summary or "No major bottleneck detected.")
            rec_step = getattr(report, 'recommended_next_step', None) or "Open Investigate for details."
            self.lbl_l2_fix_label.config(text=f"What to try: {rec_step}", fg=ACCENT_FOCUS)
        else:
            self.lbl_l2_conf.config(text="")
            self.lbl_l2_detail.config(text=bn_sub or "Not enough data to isolate a bottleneck.")
            self.lbl_l2_fix_label.config(text="What to try: Run a capture to inspect frame bottlenecks.", fg=ACCENT_FOCUS)

        # ---------------------------------------------------------------------
        # TAB 2 INVESTIGATE UPDATES
        # ---------------------------------------------------------------------
        self._suspect_row_metadata: Dict[str, Dict[str, Any]] = {}
        suspects_list = []
        if discovery.get('suspect_assessments'):
            suspects_list = discovery['suspect_assessments']
        elif hasattr(report, 'suspect_assessments') and report.suspect_assessments:
            suspects_list = report.suspect_assessments

        self.card_inv_status['val'].config(text=friendly_verdict, fg=status_col)
        self.card_inv_status['sub'].config(text=fps_sub)
        self.card_inv_tail['val'].config(text=dur_short)
        self.card_inv_tail['sub'].config(text=frames_sub)
        self.card_inv_clusters['val'].config(text=f"{stutter_cnt}")
        self.card_inv_clusters['sub'].config(text=stutter_sub)
        self.card_inv_primary['val'].config(text=bn_title)
        self.card_inv_primary['sub'].config(text=bn_sub or "top limiter")

        self._render_structured_report(report.format_human_report())

        for item in self.tree_inv_suspects.get_children():
            self.tree_inv_suspects.delete(item)
        self._hide_suspect_tooltip()
        lbl_det = getattr(self, 'lbl_inv_suspect_detail', None)
        if lbl_det is not None:
            try:
                lbl_det.config(text="Click or hover a suspect above to see details and fix steps.")
            except Exception:
                pass

        # 1. Active issues (skip idle-phase false mod hotspots)
        for ts in top_suspects:
            if is_idle_wait_hotspot(ts):
                continue
            row = format_suspect_row("active_issue", ts)
            tag = "high" if row["status"] == "HIGH" else ("moderate" if row["status"] == "MODERATE" else "")
            iid = self.tree_inv_suspects.insert(
                "", tk.END, values=(row["name"], row["status"], row["finding"]),
                tags=(tag,) if tag else (),
            )
            self._suspect_row_metadata[f"inv:{iid}"] = {
                'kind': 'active_issue',
                'issue_id': ts.get('issue_id'),
                'title': ts.get('suspect') or row["name"],
                'subsystem': ts.get('subsystem') or row["name"],
                'group': ts.get('group', 'Runtime'),
                'detail': row["detail"],
            }

        # Split assessments into Possible vs Cleared so Rejected/Cleared sink to the bottom
        possible_rows = []
        cleared_rows = []
        for s in suspects_list:
            row = format_suspect_row("assessment", s)
            if row["status"] == "CLEARED":
                if row["name"] == "GPU Load" and row["finding"] == "GPU maxed out":
                    continue  # already shown as active HIGH 'GPU Saturated' at the top
                cleared_rows.append(row)
            else:
                possible_rows.append(row)

        # 2. Possible contributors
        for row in possible_rows:
            iid = self.tree_inv_suspects.insert(
                "", tk.END, values=(row["name"], row["status"], row["finding"]), tags=("possible",),
            )
            self._suspect_row_metadata[f"inv:{iid}"] = {'kind': 'assessment', 'detail': row["detail"]}

        # 3. User ruled-out items
        for ro in ruled_out_list:
            row = format_suspect_row("ruled_out", ro)
            iid = self.tree_inv_suspects.insert(
                "", tk.END, values=(row["name"], row["status"], row["finding"]), tags=("ruled_out",),
            )
            self._suspect_row_metadata[f"inv:{iid}"] = {
                'kind': 'ruled_out',
                'issue_id': ro.get('issue_id') or '',
                'title': ro.get('title') or ro.get('issue_id') or 'Hypothesis',
                'detail': row["detail"],
            }

        # 4. Cleared / rejected checks at the bottom (muted)
        for row in cleared_rows:
            iid = self.tree_inv_suspects.insert(
                "", tk.END, values=(row["name"], row["status"], row["finding"]), tags=("cleared",),
            )
            self._suspect_row_metadata[f"inv:{iid}"] = {'kind': 'assessment', 'detail': row["detail"]}

    def _on_inv_suspect_select(self, _event=None):
        try:
            sel = self.tree_inv_suspects.selection()
            if not sel:
                return
            meta = (getattr(self, '_suspect_row_metadata', None) or {}).get(f"inv:{sel[0]}") or {}
            detail = meta.get('detail')
            if detail and hasattr(self, 'lbl_inv_suspect_detail'):
                self.lbl_inv_suspect_detail.config(text=detail)
        except Exception:
            pass

    def _on_inv_suspect_motion(self, event):
        try:
            iid = self.tree_inv_suspects.identify_row(event.y)
            if iid != getattr(self, '_suspect_hover_iid', None):
                self._hide_suspect_tooltip()
                self._suspect_hover_iid = iid
                if iid:
                    rx = event.x_root + 14
                    ry = event.y_root + 14
                    self._suspect_tip_after = self.root.after(
                        900, lambda i=iid, x=rx, y=ry: self._show_suspect_tooltip(i, x, y)
                    )
        except Exception:
            pass

    def _show_suspect_tooltip(self, iid: str, rx: int, ry: int):
        try:
            self._suspect_tip_after = None
            if iid != getattr(self, '_suspect_hover_iid', None):
                return
            meta = (getattr(self, '_suspect_row_metadata', None) or {}).get(f"inv:{iid}") or {}
            detail = meta.get('detail')
            if not detail:
                return
            mono = getattr(self, 'font_mono', 'Consolas')
            win = tk.Toplevel(self.root)
            win.wm_overrideredirect(True)
            win.wm_geometry(f"+{rx}+{ry}")
            lbl = tk.Label(
                win,
                text=detail,
                font=(mono, 8),
                fg=TEXT_PRIMARY,
                bg=BG_PRIMARY,
                relief=tk.FLAT,
                highlightthickness=1,
                highlightbackground=BORDER_STRONG,
                padx=8,
                pady=6,
                justify=tk.LEFT,
                wraplength=380,
            )
            lbl.pack()
            self._suspect_tip_win = win
        except Exception:
            pass

    def _hide_suspect_tooltip(self):
        try:
            if getattr(self, '_suspect_tip_after', None) is not None:
                self.root.after_cancel(self._suspect_tip_after)
                self._suspect_tip_after = None
            if getattr(self, '_suspect_tip_win', None) is not None:
                self._suspect_tip_win.destroy()
                self._suspect_tip_win = None
            self._suspect_hover_iid = None
        except Exception:
            pass

    def _render_structured_report(self, text: str):
        txt = self.txt_inv_structured
        txt.delete("1.0", tk.END)
        lines = text.splitlines(keepends=True)
        for i, chunk in enumerate(lines):
            s = chunk.lstrip()
            tag = None
            if s.startswith("# ") or s.startswith("====") or s.startswith("####"):
                tag = "h1"
            elif s.startswith("## "):
                tag = "h2"
            elif s.startswith("### "):
                tag = "h3"
            elif s.startswith("|---"):
                tag = "table_sep"
            elif s.startswith("| ") and i + 1 < len(lines) and lines[i + 1].lstrip().startswith("|---"):
                tag = "table_hdr"
            if tag:
                txt.insert(tk.END, chunk, tag)
            else:
                txt.insert(tk.END, chunk)

    def _copy_investigation_report(self):
        text = self.txt_inv_structured.get("1.0", "end-1c").strip()
        if not text:
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.root.update_idletasks()
        except tk.TclError:
            return
        prior = getattr(self, "_copy_reset_after_id", None)
        if prior is not None:
            try:
                self.root.after_cancel(prior)
            except tk.TclError:
                pass
        try:
            self.btn_copy_report.config(text="✓ Copied!")
        except tk.TclError:
            return

        def _reset():
            self._copy_reset_after_id = None
            try:
                self.btn_copy_report.config(text="⧉ Copy Report")
            except tk.TclError:
                pass

        self._copy_reset_after_id = self.root.after(1500, _reset)

    def _rule_out_primary_finding(self):
        pi = getattr(self, '_current_primary_issue', None)
        if not isinstance(pi, dict) or not pi.get('issue_id'):
            messagebox.showinfo("No Primary Hypothesis", "There is no active primary hypothesis to rule out.")
            return
        issue_id = str(pi.get('issue_id'))
        title = str(pi.get('title') or issue_id)
        sess_id = getattr(getattr(self, 'current_report', None), 'session_id', None)
        RuledOutHypothesesStore.rule_out(
            issue_id=issue_id,
            title=title,
            subsystem=str(pi.get('subsystem') or ''),
            group=str(pi.get('category') or ''),
            reason="Tested & ruled out by user",
            session_id=sess_id,
        )
        self._run_investigation(async_ui=True)

    def _rule_out_selected_suspect(self, tree: ttk.Treeview):
        selected = tree.selection()
        if not selected:
            messagebox.showinfo("Select Hypothesis", "Select a suspect row in the table below first, then click 'Rule Out'.")
            return
        prefix = "inv"
        meta = (getattr(self, '_suspect_row_metadata', None) or {}).get(f"{prefix}:{selected[0]}")
        if not meta or not meta.get('issue_id'):
            messagebox.showinfo(
                "Subsystem Row Selected",
                "Select an actionable [Mod], [Config], or [Runtime] hypothesis row at the top of the table to rule it out."
            )
            return
        if meta.get('kind') == 'ruled_out':
            messagebox.showinfo("Already Ruled Out", f"'{meta.get('title')}' is already in Permanently Ruled-Out Hypotheses.")
            return
        sess_id = getattr(getattr(self, 'current_report', None), 'session_id', None)
        RuledOutHypothesesStore.rule_out(
            issue_id=str(meta['issue_id']),
            title=str(meta.get('title') or meta['issue_id']),
            subsystem=str(meta.get('subsystem') or ''),
            group=str(meta.get('group') or ''),
            reason="Tested & ruled out by user",
            session_id=sess_id,
        )
        self._run_investigation(async_ui=True)

    def _restore_selected_suspect(self, tree: ttk.Treeview):
        selected = tree.selection()
        if not selected:
            messagebox.showinfo("Select Ruled-Out Hypothesis", "Select a [Ruled Out] row in the table to restore it.")
            return
        prefix = "inv"
        meta = (getattr(self, '_suspect_row_metadata', None) or {}).get(f"{prefix}:{selected[0]}")
        if not meta or meta.get('kind') != 'ruled_out' or not meta.get('issue_id'):
            messagebox.showinfo("Not Ruled Out", "Select a row marked [Ruled Out] to restore it to active evaluation.")
            return
        RuledOutHypothesesStore.restore(str(meta['issue_id']))
        self._run_investigation(async_ui=True)

    # =========================================================================
    # REFRESH & HISTORY MANAGEMENT
    # =========================================================================
    def _refresh_sessions(self, select_session: Optional[str] = None):
        if not os.path.exists(RAW_TELEMETRY_DIR):
            return
        for item in self.tree_sessions.get_children():
            self.tree_sessions.delete(item)

        sessions = []
        for d in sorted(os.listdir(RAW_TELEMETRY_DIR), reverse=True):
            f_path = os.path.join(RAW_TELEMETRY_DIR, d)
            if os.path.isdir(f_path):
                meta_path = os.path.join(f_path, "metadata.json")
                mode = "Standard"
                st = ""
                dur = "In progress"
                samples = 0
                frame_count = 0
                frames_from_probe = False
                m = {}
                if os.path.exists(meta_path):
                    try:
                        with open(meta_path, 'r', encoding='utf-8') as f:
                            m = json.load(f)
                            mode = m.get('mode', 'Standard')
                            st = m.get('start_time', '')[:19].replace('T', ' ')
                            if m.get('duration_seconds'):
                                dur = f"{m['duration_seconds']}s"
                            samples = m.get('total_samples', 0)
                            acct = m.get('frame_stream_accounting', {})
                            if 'persisted_frame_events' in acct:
                                frame_count = acct.get('persisted_frame_events', 0)
                            else:
                                fps_stats = m.get('frame_provider_stats', {})
                                frame_count = fps_stats.get('valid_frame_events', 0)
                    except Exception:
                        pass
                # Check frames file if metadata lacks it or shows 0
                frames_f = os.path.join(f_path, "frame_events.jsonl")
                if frame_count == 0 and os.path.isfile(frames_f) and os.path.getsize(frames_f) > 0:
                    try:
                        with open(frames_f, 'r', encoding='utf-8') as f:
                            frame_count = sum(1 for line in f if line.strip())
                    except Exception:
                        pass
                if frame_count == 0:
                    probe_cnt = int(m.get('probe_frame_count') or 0)
                    if probe_cnt > 0:
                        frame_count = probe_cnt
                        frames_from_probe = True
                    else:
                        probe_f = os.path.join(f_path, "valinor_probe.jsonl")
                        if os.path.isfile(probe_f) and os.path.getsize(probe_f) > 0:
                            try:
                                with open(probe_f, 'r', encoding='utf-8') as f:
                                    probe_cnt = sum(1 for line in f if line.strip())
                                if probe_cnt > 0:
                                    frame_count = probe_cnt
                                    frames_from_probe = True
                            except Exception:
                                pass

                sessions.append((d, mode, st, dur, samples, frame_count))
                frame_label = f"{frame_count} frames (probe)" if frames_from_probe else f"{frame_count} frames"
                self.tree_sessions.insert("", tk.END, values=(d, mode, st, dur, f"{samples} samples", frame_label))

        session_names = [s[0] for s in sessions]
        if hasattr(self, 'combo_cmp_a'):
            self.combo_cmp_a['values'] = session_names
            self.combo_cmp_b['values'] = session_names
        if hasattr(self, 'combo_inv_session'):
            self.combo_inv_session['values'] = session_names

        if not session_names:
            if hasattr(self, 'combo_cmp_a'):
                self.combo_cmp_a.set("")
                self.combo_cmp_b.set("")
            if hasattr(self, 'combo_inv_session'):
                self.combo_inv_session.set("")
            return

        if select_session and select_session in session_names:
            sel_idx = session_names.index(select_session)
            if hasattr(self, 'combo_inv_session'):
                self.combo_inv_session.current(sel_idx)
            if hasattr(self, 'combo_cmp_b'):
                self.combo_cmp_b.current(sel_idx)
                other_idx = 1 if (sel_idx == 0 and len(session_names) >= 2) else 0
                self.combo_cmp_a.current(other_idx)
        elif len(session_names) >= 2:
            if hasattr(self, 'combo_cmp_a'):
                self.combo_cmp_a.current(1)
                self.combo_cmp_b.current(0)
            if hasattr(self, 'combo_inv_session'):
                self.combo_inv_session.current(0)
        else:
            if hasattr(self, 'combo_cmp_a'):
                self.combo_cmp_a.current(0)
                self.combo_cmp_b.current(0)
            if hasattr(self, 'combo_inv_session'):
                self.combo_inv_session.current(0)

    def _on_session_double_click(self):
        selected = self.tree_sessions.selection()
        if not selected:
            return
        item = self.tree_sessions.item(selected[0])
        vals = item.get('values') or []
        if not vals:
            return
        s_name = str(vals[0])
        self.combo_inv_session.set(s_name)
        self.notebook.select(self.tab_investigate)
        self._run_investigation(async_ui=True)

    # =========================================================================
    # FIX VERIFICATION / A-B COMPARISON
    # =========================================================================
    def _run_comparison(self, async_ui: bool = False):
        s_a = self.combo_cmp_a.get()
        s_b = self.combo_cmp_b.get()
        if not s_a or not s_b:
            messagebox.showinfo("Select Sessions", "Please select two sessions to compare.")
            return

        if getattr(self, '_is_comparing', False):
            return

        def load_stream(s_name):
            path = os.path.join(RAW_TELEMETRY_DIR, s_name, "telemetry_stream.jsonl")
            samples = []
            if os.path.exists(path):
                with open(path, 'r', encoding='utf-8') as f:
                    for line in f:
                        try:
                            samples.append(json.loads(line))
                        except Exception:
                            pass
            return samples

        samples_a = load_stream(s_a)
        samples_b = load_stream(s_b)

        if not samples_a or not samples_b:
            messagebox.showwarning("Incomplete Data", "One or both selected sessions contain 0 telemetry samples.")
            return

        def get_avgs(s_list):
            mc_cpu = [s.get('mc_cpu_pct') for s in s_list if s.get('mc_cpu_pct') is not None]
            p_cpu = [s.get('p_cores_avg') for s in s_list if s.get('p_cores_avg') is not None]
            gpu_3d = [(s.get('gpu') or {}).get('gpu_3d_raw_pct') for s in s_list if (s.get('gpu') or {}).get('gpu_3d_raw_pct') is not None]
            return {
                'cpu': round(sum(mc_cpu)/max(1, len(mc_cpu)), 1) if mc_cpu else 0.0,
                'p_core': round(sum(p_cpu)/max(1, len(p_cpu)), 1) if p_cpu else 0.0,
                'gpu': round(sum(gpu_3d)/max(1, len(gpu_3d)), 1) if gpu_3d else 0.0
            }

        m_a = get_avgs(samples_a)
        m_b = get_avgs(samples_b)

        p_a_path = os.path.join(RAW_TELEMETRY_DIR, s_a)
        p_b_path = os.path.join(RAW_TELEMETRY_DIR, s_b)

        self._is_comparing = True
        cmp_start_mono = time.monotonic()
        btn_cmp = getattr(self, 'btn_run_cmp', None)
        if btn_cmp is not None:
            try:
                btn_cmp.config(state=tk.DISABLED, text="⏳ Verifying...")
            except Exception:
                pass
        for cb_attr in ('combo_cmp_a', 'combo_cmp_b'):
            cb = getattr(self, cb_attr, None)
            if cb is not None:
                try:
                    cb.config(state="disabled")
                except Exception:
                    pass

        def _set_cmp_busy(elapsed_s: float):
            lbl_cmp = getattr(self, 'lbl_cmp_status', None)
            if lbl_cmp is not None:
                try:
                    lbl_cmp.config(
                        text=f"⏳ Comparing sessions ({elapsed_s:.1f}s) — analyzing A vs B...",
                        fg=ACCENT_FOCUS,
                    )
                except Exception:
                    pass

        _set_cmp_busy(0.0)
        card_res = getattr(self, 'card_cmp_res', None)
        if isinstance(card_res, dict):
            try:
                card_res['val'].config(text="RUNNING...")
            except Exception:
                pass
        txt_cmp = getattr(self, 'txt_cmp_output', None)
        if txt_cmp is not None:
            try:
                txt_cmp.delete("1.0", tk.END)
                txt_cmp.insert(
                    tk.END,
                    f"⏳ Running Fix Verification & A/B Comparison...\n"
                    f"  Baseline (A): {s_a}\n"
                    f"  Test (B):     {s_b}\n\n"
                    "Analyzing both sessions (frames, telemetry & JFR)... please wait.",
                )
            except Exception:
                pass
        try:
            self.root.config(cursor="watch")
            self.root.update_idletasks()
        except Exception:
            pass

        def _finish_cmp(rep_a: Any, rep_b: Any, err: Optional[Exception]):
            self._is_comparing = False
            elapsed_s = time.monotonic() - cmp_start_mono
            try:
                self.root.config(cursor="")
            except Exception:
                pass
            if btn_cmp is not None:
                try:
                    btn_cmp.config(state=tk.NORMAL, text="Verify Improvement")
                except Exception:
                    pass
            for cb_attr in ('combo_cmp_a', 'combo_cmp_b'):
                cb = getattr(self, cb_attr, None)
                if cb is not None:
                    try:
                        cb.config(state="readonly")
                    except Exception:
                        pass
            lbl_cmp = getattr(self, 'lbl_cmp_status', None)
            if err is not None:
                if lbl_cmp is not None:
                    try:
                        lbl_cmp.config(text=f"✖ Comparison failed ({elapsed_s:.1f}s)", fg=COLOR_DANGER)
                    except Exception:
                        pass
                messagebox.showerror("Comparison Error", f"Failed analyzing sessions:\n{err}")
                return
            if lbl_cmp is not None:
                try:
                    lbl_cmp.config(text=f"✔ Compared in {elapsed_s:.1f}s", fg=COLOR_SUCCESS)
                except Exception:
                    pass
            self._render_comparison_results(s_a, s_b, samples_a, samples_b, m_a, m_b, rep_a, rep_b)

        if not async_ui:
            ra, rb, cerr = None, None, None
            try:
                ra = AutonomousPerformanceInvestigator.investigate_session(p_a_path)
                rb = AutonomousPerformanceInvestigator.investigate_session(p_b_path)
            except Exception as e:
                cerr = e
            _finish_cmp(ra, rb, cerr)
            return

        state = {'done': False, 'ra': None, 'rb': None, 'err': None}

        def _cmp_worker():
            try:
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=2) as pool:
                    fut_a = pool.submit(AutonomousPerformanceInvestigator.investigate_session, p_a_path)
                    fut_b = pool.submit(AutonomousPerformanceInvestigator.investigate_session, p_b_path)
                    state['ra'] = fut_a.result()
                    state['rb'] = fut_b.result()
            except Exception as e:
                state['err'] = e
            finally:
                state['done'] = True

        worker = threading.Thread(target=_cmp_worker, name="ValinorCompareWorker", daemon=True)
        worker.start()

        def _poll_cmp():
            if not state['done']:
                _set_cmp_busy(time.monotonic() - cmp_start_mono)
                try:
                    self.root.after(80, _poll_cmp)
                except Exception:
                    pass
                return
            _finish_cmp(state['ra'], state['rb'], state['err'])

        try:
            self.root.after(80, _poll_cmp)
        except Exception:
            worker.join(timeout=60.0)
            _finish_cmp(state['ra'], state['rb'], state['err'])

    def _render_comparison_results(self, s_a: str, s_b: str, samples_a: List[Any], samples_b: List[Any],
                                   m_a: Dict[str, float], m_b: Dict[str, float], rep_a: Any, rep_b: Any):

        p99_a = getattr(rep_a, 'p99_ms', None)
        p99_b = getattr(rep_b, 'p99_ms', None)
        max_a = getattr(rep_a, 'max_hitch_ms', None)
        max_b = getattr(rep_b, 'max_hitch_ms', None)
        clusters_a = getattr(rep_a, 'hitch_clusters', None) or []
        clusters_b = getattr(rep_b, 'hitch_clusters', None) or []

        if isinstance(p99_a, (int, float)) and isinstance(p99_b, (int, float)):
            p99_delta = p99_b - p99_a
            p99_pct = (p99_delta / p99_a * 100.0) if p99_a > 0 else 0.0
            p99_delta_str = f"{p99_delta:+.1f} ms"
            p99_pct_str = f"{p99_pct:+.1f}% vs baseline"
        else:
            p99_delta = None
            p99_pct = None
            p99_delta_str = "N/A"
            p99_pct_str = "frame data missing"

        gpu_delta = m_b['gpu'] - m_a['gpu']
        cpu_delta = m_b['cpu'] - m_a['cpu']

        if p99_delta is not None and (
            p99_delta < -15.0 or (isinstance(max_a, (int, float)) and isinstance(max_b, (int, float)) and max_b < max_a * 0.7)
        ):
            verdict = "VERIFIED IMPROVEMENT"
        elif p99_delta is not None and p99_delta > 15.0:
            verdict = "REGRESSION DETECTED"
        else:
            verdict = "INCONCLUSIVE / FLAT"

        self.card_cmp_res['val'].config(text=verdict)
        self.card_cmp_p99['val'].config(text=p99_delta_str)
        self.card_cmp_p99['sub'].config(text=p99_pct_str)
        self.card_cmp_gpu['val'].config(text=f"{gpu_delta:+.1f}%")
        self.card_cmp_gpu['sub'].config(text=f"{m_a['gpu']}% ➔ {m_b['gpu']}%")
        self.card_cmp_cpu['val'].config(text=f"{cpu_delta:+.1f}%")
        self.card_cmp_cpu['sub'].config(text=f"{m_a['cpu']}% ➔ {m_b['cpu']}%")

        p99_a_s = f"{p99_a:.1f} ms" if isinstance(p99_a, (int, float)) else "N/A"
        p99_b_s = f"{p99_b:.1f} ms" if isinstance(p99_b, (int, float)) else "N/A"
        max_a_s = f"{max_a:.1f} ms" if isinstance(max_a, (int, float)) else "N/A"
        max_b_s = f"{max_b:.1f} ms" if isinstance(max_b, (int, float)) else "N/A"
        p99_tail_delta = f"(Delta: {p99_delta:+.1f} ms, {p99_pct:+.1f}%)" if p99_delta is not None else "(Delta: N/A)"

        out = [
            f"=== FIX VERIFICATION & A/B COMPARISON ===",
            f"Baseline Session (A): {s_a} ({len(samples_a)} samples)",
            f"Test Session (B):     {s_b} ({len(samples_b)} samples)",
            "-"*55,
            f"p99 Frame Interval:   {p99_a_s} ➔ {p99_b_s}  {p99_tail_delta}",
            f"Worst Presentation:   {max_a_s} ➔ {max_b_s}",
            f"Severe Hitch Clusters:{len(clusters_a)} ➔ {len(clusters_b)}",
            f"Minecraft CPU Avg:    {m_a['cpu']}% ➔ {m_b['cpu']}%  (Delta: {cpu_delta:+.1f}%)",
            f"GPU 3D Engine Avg:    {m_a['gpu']}% ➔ {m_b['gpu']}%  (Delta: {gpu_delta:+.1f}%)",
            "-"*55,
            f"Verification Verdict: {verdict}"
        ]
        self.txt_cmp_output.delete("1.0", tk.END)
        self.txt_cmp_output.insert(tk.END, "\n".join(out))


if __name__ == "__main__":
    root = tk.Tk()
    app = DashboardApp(root)
    root.mainloop()
