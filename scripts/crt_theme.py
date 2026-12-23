"""
Minecraft Overworld CRT / Retrowave Engineering Studio Theme & 8x8 Bayer Dither Engine.

Combines the Project Engineer Modern Studio CRT aesthetic (pitch-black hardware base,
crisp 1px wireframe controls, monospace stack, WCAG AA contrast) with Minecraft
Overworld block & liquid textures rendered via 2x2px quantized 8x8 ordered Bayer
dithering:
- Phosphor grass-top overhang dissolving into earthen dirt-block brown
- Pixel-ripple Minecraft water cyan strip & shimmering 3-zone Bayer progress/activity bar
"""

import math
import threading
import tkinter as tk
from tkinter import font as tkfont
from typing import Dict, List, Optional, Tuple

try:
    from PIL import Image, ImageTk
    _HAS_PIL = True
except Exception:
    Image = None
    ImageTk = None
    _HAS_PIL = False


# =============================================================================
# CANONICAL 8x8 ORDERED BAYER THRESHOLD MATRIX
# =============================================================================
BAYER_8X8 = (
    (0, 32, 8, 40, 2, 34, 10, 42),
    (48, 16, 56, 24, 50, 18, 58, 26),
    (12, 44, 4, 36, 14, 46, 6, 38),
    (60, 28, 52, 20, 62, 30, 54, 22),
    (3, 35, 11, 43, 1, 33, 9, 41),
    (51, 19, 59, 27, 49, 17, 57, 25),
    (15, 47, 7, 39, 13, 45, 5, 37),
    (63, 31, 55, 23, 61, 29, 53, 21),
)


# =============================================================================
# OVERWORLD CRT PALETTE TOKENS (WCAG AA >= 4.5:1)
# =============================================================================
OVERWORLD_CRT: Dict[str, str] = {
    # Pitch-black CRT tube + elevated obsidian/slate-earth chrome
    "bg_app": "#050705",
    "bg_sidebar": "#070A07",
    "bg_surface": "#0B0F0B",
    "bg_elevated": "#141B14",
    "bg_input": "#060906",
    "bg_btn": "#141C14",
    "bg_btn_primary": "#132B16",
    "bg_btn_water": "#0B2233",
    "bg_btn_danger": "#240A10",
    # Crisp 1px wireframe borders (dirt-brown structural, phosphor grass & water active)
    "border_subtle": "#4D3A26",
    "border_btn": "#7A5C3E",
    "border_strong": "#5CE65C",
    "border_focus": "#8CFF8C",
    "border_water": "#38BDF8",
    # Monospace ink tokens (all >= 4.5:1 against bg_app / bg_surface / bg_elevated)
    "fg_primary": "#D8F5D8",
    "fg_secondary": "#9EC29E",
    "fg_muted": "#A68B6B",
    "fg_heading": "#6BFF6B",
    "fg_accent": "#4DD6FF",
    # Accents & semantic statuses
    "accent_primary": "#5CE65C",
    "accent_hover": "#8CFF8C",
    "accent_water": "#38BDF8",
    "accent_water_hover": "#8AE0FF",
    "status_running": "#5CE65C",
    "status_success": "#5CE65C",
    "status_warning": "#F5B841",
    "status_danger": "#FF4D6D",
    "status_neutral": "#A68B6B",
    # 8x8 Bayer dither ramps — Grass + Dirt + Water
    "grass_bright": "#6BFF6B",
    "grass_mid": "#2EAD3B",
    "dirt_light": "#8C5E3C",
    "dirt_mid": "#593B24",
    "dirt_dark": "#2E1E12",
    "water_tip": "#A8EEFF",
    "water_mid": "#38BDF8",
    "water_dark": "#1668B8",
    "water_track": "#0B223D",
    "dither_track": "#171F17",
    # Subtle lowkey (~6-10% lifted) Minecraft biome/texture ambient dither colors
    "ambient_water": "#081C2E",
    "ambient_dirt": "#1C120B",
    "ambient_grass": "#0B1F0F",
    "ambient_stone": "#132119",
    # Font stack
    "font_mono": "Cascadia Mono",
}


def hex_to_rgb(hex_color: str) -> Tuple[int, int, int]:
    """Parse '#RRGGBB' into an (r, g, b) integer tuple."""
    h = hex_color.strip().lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def relative_luminance(hex_color: str) -> float:
    """Compute WCAG 2.x relative luminance for an sRGB '#RRGGBB' color."""
    r, g, b = (c / 255.0 for c in hex_to_rgb(hex_color))
    lin = lambda c: c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


def contrast_ratio(fg_hex: str, bg_hex: str) -> float:
    """Return WCAG contrast ratio (>= 1.0) between two hex colors."""
    l1 = relative_luminance(fg_hex)
    l2 = relative_luminance(bg_hex)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def contrast_fg_for_bg(bg_hex: str, light_fg: str = "#ffffff", dark_fg: str = "#050705") -> str:
    """Pick light_fg or dark_fg for maximum WCAG contrast against bg_hex."""
    lum = relative_luminance(bg_hex)
    return dark_fg if ((lum + 0.05) / 0.0525) >= (1.05 / (lum + 0.05)) else light_fg


def resolve_crt_mono_font(root: Optional[tk.Misc] = None) -> str:
    """Resolve the best available hardware-terminal monospace font."""
    stack = ("Cascadia Mono", "Consolas", "Courier New")
    if root is None or not isinstance(root, tk.Misc):
        return "Consolas"
    try:
        available = {f.lower(): f for f in tkfont.families(root)}
        for candidate in stack:
            if candidate.lower() in available:
                return available[candidate.lower()]
    except Exception:
        pass
    return "Consolas"


def _button_variant_colors(variant: str) -> Dict[str, str]:
    t = OVERWORLD_CRT
    if variant == "primary":
        return {
            "bg": t["bg_btn_primary"],
            "fg": t["fg_heading"],
            "border": t["border_strong"],
            "hover_bg": t["accent_primary"],
            "hover_fg": contrast_fg_for_bg(t["accent_primary"]),
            "hover_border": t["border_focus"],
            "disabled_bg": t["bg_elevated"],
            "disabled_fg": t["fg_muted"],
        }
    if variant == "water":
        return {
            "bg": t["bg_btn_water"],
            "fg": t["water_tip"],
            "border": t["border_water"],
            "hover_bg": t["accent_water"],
            "hover_fg": contrast_fg_for_bg(t["accent_water"]),
            "hover_border": t["water_tip"],
            "disabled_bg": t["bg_elevated"],
            "disabled_fg": t["fg_muted"],
        }
    if variant == "danger":
        return {
            "bg": t["bg_btn_danger"],
            "fg": t["status_danger"],
            "border": t["status_danger"],
            "hover_bg": t["status_danger"],
            "hover_fg": "#ffffff",
            "hover_border": "#ff859d",
            "disabled_bg": t["bg_elevated"],
            "disabled_fg": t["fg_muted"],
        }
    # default wireframe variant (dirt-brown border)
    return {
        "bg": t["bg_btn"],
        "fg": t["fg_primary"],
        "border": t["border_btn"],
        "hover_bg": t["bg_elevated"],
        "hover_fg": t["fg_heading"],
        "hover_border": t["border_strong"],
        "disabled_bg": t["bg_surface"],
        "disabled_fg": t["fg_muted"],
    }


def apply_wireframe_variant(btn: tk.Button, variant: str = "default", enabled: bool = True) -> None:
    """Update wireframe button variant & hover bindings dynamically."""
    spec = _button_variant_colors(variant)
    btn._crt_variant_spec = spec  # type: ignore[attr-defined]
    if enabled:
        btn.config(
            bg=spec["bg"],
            fg=spec["fg"],
            activebackground=spec["hover_bg"],
            activeforeground=spec["hover_fg"],
            highlightbackground=spec["border"],
            highlightcolor=spec["hover_border"],
            highlightthickness=1,
            relief=tk.FLAT,
            bd=0,
            disabledforeground=spec["disabled_fg"],
            state=tk.NORMAL,
        )
    else:
        btn.config(
            bg=spec["disabled_bg"],
            fg=spec["disabled_fg"],
            highlightbackground=OVERWORLD_CRT["border_subtle"],
            highlightcolor=OVERWORLD_CRT["border_subtle"],
            highlightthickness=1,
            relief=tk.FLAT,
            bd=0,
            disabledforeground=spec["disabled_fg"],
            state=tk.DISABLED,
        )


def style_wireframe_button(btn: tk.Button, variant: str = "default") -> tk.Button:
    """Apply tactile 1px CRT wireframe chrome and WCAG-safe hover inversion."""
    apply_wireframe_variant(btn, variant=variant, enabled=(str(btn.cget("state")) != "disabled"))

    if not getattr(btn, "_crt_hover_bound", False):
        def _on_enter(_evt):
            if str(btn.cget("state")) == "disabled":
                return
            sp = getattr(btn, "_crt_variant_spec", None)
            if sp:
                btn.config(bg=sp["hover_bg"], fg=sp["hover_fg"], highlightbackground=sp["hover_border"])

        def _on_leave(_evt):
            sp = getattr(btn, "_crt_variant_spec", None)
            if not sp:
                return
            if str(btn.cget("state")) == "disabled":
                btn.config(bg=sp["disabled_bg"], fg=sp["disabled_fg"], highlightbackground=OVERWORLD_CRT["border_subtle"])
            else:
                btn.config(bg=sp["bg"], fg=sp["fg"], highlightbackground=sp["border"])

        btn.bind("<Enter>", _on_enter, add="+")
        btn.bind("<Leave>", _on_leave, add="+")
        btn._crt_hover_bound = True  # type: ignore[attr-defined]

    return btn


def _canvas_px(widget: tk.Misc, dim: str, fallback: int = 0) -> int:
    """Safely read rendered Canvas pixel width/height without crashing on '10c' defaults."""
    try:
        val = int(widget.winfo_width() if dim == "width" else widget.winfo_height())
        if val > 1:
            return val
    except Exception:
        pass
    try:
        raw = str(widget.cget(dim) or "").strip()
        if raw.isdigit():
            return int(raw)
    except Exception:
        pass
    return fallback


def _paint_bayer_cells(
    width: int,
    height: int,
    cell_fn,
) -> Optional[object]:
    """Render a PhotoImage on a 2x2px ordered-Bayer grid via Pillow."""
    if not _HAS_PIL or width <= 1 or height <= 1:
        return None
    cols = max(1, (width + 1) // 2)
    rows = max(1, (height + 1) // 2)
    small = Image.new("RGB", (cols, rows))
    px = small.load()
    for cy in range(rows):
        b_row = BAYER_8X8[cy & 7]
        for cx in range(cols):
            thr = (b_row[cx & 7] + 0.5) / 64.0
            px[cx, cy] = cell_fn(cx, cy, cols, rows, thr)
    full = small.resize((width, height), resample=Image.NEAREST)
    return ImageTk.PhotoImage(full)


class DitheredBanner(tk.Canvas):
    """
    Horizontal 2x2px 8x8 Bayer-dithered banner.

    Styles:
    - "grass_dirt": Minecraft grass-top overhang dissolving via ordered Bayer
      dithering into dirt-block browns and into pitch-black CRT tube (`bg_app`).
    - "dirt_rule": Thin dirt-brown horizontal separator rule with optional phosphor
      strobe flash on tab switch.
    """

    def __init__(self, parent: tk.Misc, style: str = "grass_dirt", height: int = 16, **kwargs):
        bg = kwargs.pop("bg", OVERWORLD_CRT["bg_app"])
        super().__init__(parent, height=height, bg=bg, highlightthickness=0, bd=0, **kwargs)
        self.banner_style = style
        self.banner_height = height
        self._photo = None
        self._cached_key = None
        self._strobe = False
        self.bind("<Configure>", self._on_configure, add="+")

    def flash_strobe(self, duration_ms: int = 90):
        """Brief 90ms phosphor accent pulse for tab switches."""
        self._strobe = True
        self._cached_key = None
        self._redraw()
        try:
            self.after(duration_ms, self._clear_strobe)
        except Exception:
            self._strobe = False

    def _clear_strobe(self):
        self._strobe = False
        self._cached_key = None
        self._redraw()

    def _on_configure(self, _evt=None):
        self._redraw()

    def _redraw(self):
        w = _canvas_px(self, "width", 0)
        h = max(_canvas_px(self, "height", self.banner_height), self.banner_height)
        if w <= 4 or h <= 1:
            return
        key = (w, h, self.banner_style, self._strobe)
        if key == self._cached_key:
            return
        self._cached_key = key

        c_bg = hex_to_rgb(OVERWORLD_CRT["bg_app"])
        c_g_hi = hex_to_rgb(OVERWORLD_CRT["grass_bright"])
        c_g_md = hex_to_rgb(OVERWORLD_CRT["grass_mid"])
        c_d_lt = hex_to_rgb(OVERWORLD_CRT["dirt_light"])
        c_d_md = hex_to_rgb(OVERWORLD_CRT["dirt_mid"])
        c_d_dk = hex_to_rgb(OVERWORLD_CRT["dirt_dark"])

        if self.banner_style == "dirt_rule":
            def _cell_rule(cx, cy, _cols, rows, thr):
                if self._strobe:
                    return c_g_hi if cy == 0 or thr < 0.72 else c_g_md
                if cy == 0:
                    return c_d_lt if (cx % 3 != 0 or thr < 0.6) else c_d_md
                v = 1.0 - (cy / max(1, rows))
                if v > thr * 1.1:
                    return c_d_md if thr < 0.5 else c_d_dk
                return c_bg
            cell_fn = _cell_rule
        else:
            def _cell_grass_dirt(cx, cy, _cols, rows, thr):
                # Minecraft grass-block top overhang varies across columns in 1..2 cell steps
                overhang = 2 + ((cx * 7 + (cx >> 2) * 3) % 3)  # 2..4 cells (~4..8px)
                if cy < overhang - 1:
                    return c_g_hi if (thr < 0.55 and cy == 0) else c_g_md
                if cy == overhang - 1:
                    # Grass-to-dirt jagged border
                    return c_g_md if thr < 0.52 else c_d_lt
                # Below grass overhang: textured dirt block dithering down into pitch-black CRT base
                v = (cy - overhang + 1) / max(1, rows - overhang + 1)
                density = max(0.0, (1.0 - v) ** 1.15) * 0.92
                if density <= thr:
                    return c_bg
                # Mix light / mid / dark dirt speckles deterministically via Bayer threshold
                speck = ((cx * 13 + cy * 29) & 7) / 8.0
                if v < 0.38:
                    return c_d_lt if speck > 0.55 else c_d_md
                if v < 0.72:
                    return c_d_md if thr < 0.65 else c_d_dk
                return c_d_dk

            cell_fn = _cell_grass_dirt

        photo = _paint_bayer_cells(w, h, cell_fn)
        self.delete("all")
        if photo is not None:
            self._photo = photo
            self.create_image(0, 0, anchor="nw", image=photo)


class DitheredEdgeStrip(tk.Canvas):
    """
    Left-edge vertical 8x8 Bayer-dithered card accent dissolving into `bg_surface`.

    Palettes:
    - "grass_dirt": grass-green top cap transitioning into dirt-block brown
    - "water": Minecraft pixel-water cyan wave dissolving smoothly into surface
    """

    def __init__(self, parent: tk.Misc, palette: str = "water", width: int = 14, **kwargs):
        bg = kwargs.pop("bg", OVERWORLD_CRT["bg_surface"])
        height = kwargs.pop("height", 1)
        super().__init__(parent, width=width, height=height, bg=bg, highlightthickness=0, bd=0, **kwargs)
        self.palette = palette
        self.strip_width = width
        self._photo = None
        self._cached_key = None
        self.bind("<Configure>", self._on_configure, add="+")

    def _on_configure(self, _evt=None):
        self._redraw()

    def _redraw(self):
        w = max(_canvas_px(self, "width", self.strip_width), self.strip_width)
        h = max(_canvas_px(self, "height", 24), 24)
        if w <= 2 or h <= 2:
            return
        key = (w, h, self.palette)
        if key == self._cached_key:
            return
        self._cached_key = key

        c_surf = hex_to_rgb(OVERWORLD_CRT["bg_surface"])

        if self.palette == "water":
            c_hi = hex_to_rgb(OVERWORLD_CRT["water_tip"])
            c_md = hex_to_rgb(OVERWORLD_CRT["water_mid"])
            c_dk = hex_to_rgb(OVERWORLD_CRT["water_dark"])

            def _cell_water(cx, cy, cols, _rows, thr):
                u = cx / max(1, cols * 0.88)
                density = max(0.0, 1.0 - u)
                if density <= thr:
                    return c_surf
                ripple = 0.5 + 0.5 * math.sin(cy * 0.65 + cx * 0.8)
                if cx == 0 and ripple > 0.35:
                    return c_hi
                if density > 0.62:
                    return c_md if ripple > 0.28 else c_dk
                return c_dk if thr < 0.7 else c_md

            cell_fn = _cell_water
        else:
            c_g_hi = hex_to_rgb(OVERWORLD_CRT["grass_bright"])
            c_g_md = hex_to_rgb(OVERWORLD_CRT["grass_mid"])
            c_d_lt = hex_to_rgb(OVERWORLD_CRT["dirt_light"])
            c_d_md = hex_to_rgb(OVERWORLD_CRT["dirt_mid"])
            c_d_dk = hex_to_rgb(OVERWORLD_CRT["dirt_dark"])

            def _cell_gd(cx, cy, cols, rows, thr):
                u = cx / max(1, cols * 0.88)
                density = max(0.0, 1.0 - u)
                if density <= thr:
                    return c_surf
                v = cy / max(1, rows)
                if v < 0.28:
                    return c_g_hi if cx == 0 else c_g_md
                if v < 0.36:
                    return c_g_md if thr < 0.5 else c_d_lt
                if cx == 0:
                    return c_d_lt
                return c_d_md if v < 0.7 else c_d_dk

            cell_fn = _cell_gd

        photo = _paint_bayer_cells(w, h, cell_fn)
        self.delete("all")
        if photo is not None:
            self._photo = photo
            self.create_image(0, 0, anchor="nw", image=photo)


class DitheredActivityBar(tk.Canvas):
    """
    10px Bayer-dithered activity/progress bar following the skill's 3-zone dissolve:
    - Idle: subtle dot-grid track (`BAYER_8X8[cy & 7][cx & 7] < 4`)
    - Active ("capturing" water shimmer or "investigating" grass sweep): animated
      0-25% bright glint -> 25-65% Bayer crosshatch -> 65-100% dark dissolve,
      automatically paused when the window is unfocused/minimized.
    """

    def __init__(self, parent: tk.Misc, height: int = 10, **kwargs):
        bg = kwargs.pop("bg", OVERWORLD_CRT["bg_app"])
        super().__init__(parent, height=height, bg=bg, highlightthickness=1,
                         highlightbackground=OVERWORLD_CRT["border_subtle"], bd=0, **kwargs)
        self.bar_height = height
        self._mode = "idle"
        self._phase = 0
        self._after_id = None
        self._photo = None
        self.bind("<Configure>", lambda _e: self._redraw(), add="+")
        self.bind("<Destroy>", lambda _e: self._stop_anim(), add="+")

    def set_mode(self, mode: str):
        """Set mode to 'idle', 'capturing' (water shimmer), or 'investigating' (grass sweep)."""
        mode = mode if mode in ("idle", "capturing", "investigating") else "idle"
        if mode == self._mode:
            return
        self._mode = mode
        if mode == "idle":
            self._stop_anim()
            self._redraw()
        else:
            self._phase = 0
            self._redraw()
            self._schedule_tick()

    def _stop_anim(self):
        if self._after_id is not None:
            try:
                self.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None

    def _schedule_tick(self):
        self._stop_anim()
        if self._mode == "idle":
            return
        try:
            self._after_id = self.after(100, self._tick)
        except Exception:
            self._after_id = None

    def _tick(self):
        self._after_id = None
        if self._mode == "idle":
            return
        try:
            if self.focus_displayof() is not None:
                self._phase = (self._phase + 1) % 36
                self._redraw()
        except Exception:
            pass
        self._schedule_tick()

    def _redraw(self):
        w = _canvas_px(self, "width", 0)
        h = max(_canvas_px(self, "height", self.bar_height), self.bar_height)
        if w <= 4 or h <= 1:
            return

        c_bg = hex_to_rgb(OVERWORLD_CRT["bg_app"])
        c_track = hex_to_rgb(OVERWORLD_CRT["water_track"] if self._mode == "capturing" else OVERWORLD_CRT["dither_track"])

        if self._mode == "idle":
            def _cell_idle(cx, cy, _cols, _rows, _thr):
                return c_track if BAYER_8X8[cy & 7][cx & 7] < 4 else c_bg
            cell_fn = _cell_idle
        else:
            if self._mode == "capturing":
                c_tip = hex_to_rgb(OVERWORLD_CRT["water_tip"])
                c_mid = hex_to_rgb(OVERWORLD_CRT["water_mid"])
                c_dk = hex_to_rgb(OVERWORLD_CRT["water_dark"])
            else:
                c_tip = hex_to_rgb(OVERWORLD_CRT["grass_bright"])
                c_mid = hex_to_rgb(OVERWORLD_CRT["grass_mid"])
                c_dk = hex_to_rgb(OVERWORLD_CRT["dirt_light"])

            head_frac = (self._phase / 35.0)

            def _cell_sweep(cx, cy, cols, _rows, thr):
                x_norm = cx / max(1, cols)
                # Sweeping 45%-width Bayer dissolve band wrapping cleanly around the track
                dist = (x_norm - head_frac) % 1.0
                if dist > 0.45:
                    return c_track if BAYER_8X8[cy & 7][cx & 7] < 4 else c_bg
                u = dist / 0.45
                if u < 0.25:
                    return c_tip if u < 0.18 or thr < 0.65 else c_mid
                if u < 0.65:
                    t_mix = (u - 0.25) / 0.40
                    if thr < (1.0 - t_mix) * 0.5:
                        return c_tip
                    return c_mid if thr < 0.82 else c_dk
                density = ((1.0 - u) / 0.35) ** 1.18 * 0.92
                if thr < density:
                    return c_mid if thr < density * 0.45 else c_dk
                return c_track if BAYER_8X8[cy & 7][cx & 7] < 4 else c_bg

            cell_fn = _cell_sweep

        photo = _paint_bayer_cells(w, h, cell_fn)
        self.delete("all")
        if photo is not None:
            self._photo = photo
            self.create_image(0, 0, anchor="nw", image=photo)


def _hash2(ix: int, iy: int, seed: int) -> float:
    """Fast deterministic 2D lattice hash returning [0.0, 1.0)."""
    n = (ix * 374761393 + iy * 668265263 + seed * 1597334677) & 0x7FFFFFFF
    n = (n ^ (n >> 13)) * 1274126177
    n = n ^ (n >> 16)
    return (n & 0xFFFF) / 65536.0


def _smooth(t: float) -> float:
    return t * t * (3.0 - 2.0 * t)


def _periodic_2d_fbm_field(cols: int, rows: int, seed: int) -> List[float]:
    """Compute a single seamless 2D 3-octave periodic value-noise fBm field."""
    out: List[float] = [0.0] * (cols * rows)
    octaves = ((4, 0.57, seed), (8, 0.29, seed + 101), (16, 0.14, seed + 211))
    for cy in range(rows):
        ny = cy / float(rows)
        row_off = cy * cols
        for cx in range(cols):
            nx = cx / float(cols)
            total = 0.0
            for period, amp, o_seed in octaves:
                px = nx * period
                py = ny * period
                x0 = int(px)
                y0 = int(py)
                fx = _smooth(px - x0)
                fy = _smooth(py - y0)
                ix0 = x0 % period
                ix1 = (x0 + 1) % period
                iy0 = y0 % period
                iy1 = (y0 + 1) % period
                c00 = _hash2(ix0, iy0, o_seed)
                c10 = _hash2(ix1, iy0, o_seed)
                c01 = _hash2(ix0, iy1, o_seed)
                c11 = _hash2(ix1, iy1, o_seed)
                vx0 = c00 + (c10 - c00) * fx
                vx1 = c01 + (c11 - c01) * fx
                total += (vx0 + (vx1 - vx0) * fy) * amp
            out[row_off + cx] = total
    return out


class DitheredAmbientBackdrop(tk.Canvas):
    """
    60-frame seamless 2x2px 8x8 Bayer-dithered Minecraft biome backdrop.

    Precomputes 3 seamless 2D periodic fBm basis fields once (~3ms) and blends them
    along a circular (cos, sin) phase path over 60 frames so frame 59 loops seamlessly
    into frame 0 with zero directional drift and zero UI startup lag. Thresholded into
    lowkey Minecraft water, dirt, grass, and mossy-stone tints subtly lifted above `bg_app`.
    """

    TILE_CELLS_W = 64
    TILE_CELLS_H = 48
    FRAME_COUNT = 60
    _BASIS_FIELDS: Optional[Tuple[List[float], List[float], List[float]]] = None
    _SHARED_PIL_FRAMES: List[Optional[object]] = [None] * FRAME_COUNT
    _SHARED_BUILD_STARTED: bool = False
    _SHARED_BUILD_READY: bool = False
    _SHARED_BUILD_LOCK = threading.Lock()

    @classmethod
    def _get_basis(cls) -> Tuple[List[float], List[float], List[float]]:
        if cls._BASIS_FIELDS is None:
            cls._BASIS_FIELDS = (
                _periodic_2d_fbm_field(cls.TILE_CELLS_W, cls.TILE_CELLS_H, 17),
                _periodic_2d_fbm_field(cls.TILE_CELLS_W, cls.TILE_CELLS_H, 53),
                _periodic_2d_fbm_field(cls.TILE_CELLS_W, cls.TILE_CELLS_H, 97),
            )
        return cls._BASIS_FIELDS

    @classmethod
    def _ensure_shared_frames(cls):
        if cls._SHARED_BUILD_STARTED or not _HAS_PIL:
            return
        with cls._SHARED_BUILD_LOCK:
            if cls._SHARED_BUILD_STARTED:
                return
            cls._SHARED_BUILD_STARTED = True

            def _worker():
                for i in range(cls.FRAME_COUNT):
                    try:
                        cls._SHARED_PIL_FRAMES[i] = cls.render_frame_image(i)
                    except Exception:
                        return
                cls._SHARED_BUILD_READY = True

            threading.Thread(
                target=_worker,
                name="ValinorAmbientDitherBuilder",
                daemon=True,
            ).start()

    def __init__(self, parent: tk.Misc, **kwargs):
        bg = kwargs.pop("bg", OVERWORLD_CRT["bg_app"])
        super().__init__(parent, bg=bg, highlightthickness=0, bd=0, **kwargs)
        self._frame_idx = 0
        self._paused = False
        self._after_id = None
        self._pil_frames = self._SHARED_PIL_FRAMES
        self._tk_frames: Dict[int, object] = {}
        self._tile_w = self.TILE_CELLS_W * 2
        self._tile_h = self.TILE_CELLS_H * 2
        self.bind("<Configure>", lambda _e: self._draw_current(), add="+")
        self.bind("<Destroy>", lambda _e: self._stop(), add="+")

        if _HAS_PIL:
            try:
                self.after(250, self._start_ambient)
            except Exception:
                pass

    def _start_ambient(self):
        if not self._paused:
            self._ensure_shared_frames()
            self._schedule_next()

    @classmethod
    def render_frame_image(cls, frame_idx: int) -> Optional[object]:
        """Render a single seamless 128x96 2x2px Bayer-dithered Minecraft biome tile."""
        if not _HAS_PIL:
            return None
        f_a, f_b, f_c = cls._get_basis()
        angle = 2.0 * math.pi * (frame_idx % cls.FRAME_COUNT) / float(cls.FRAME_COUNT)
        ca = 0.56
        cb = 0.30 * math.cos(angle)
        cc = 0.30 * math.sin(angle)

        b_bg = bytes(hex_to_rgb(OVERWORLD_CRT["bg_app"]))
        b_water = bytes(hex_to_rgb(OVERWORLD_CRT["ambient_water"]))
        b_dirt = bytes(hex_to_rgb(OVERWORLD_CRT["ambient_dirt"]))
        b_grass = bytes(hex_to_rgb(OVERWORLD_CRT["ambient_grass"]))
        b_stone = bytes(hex_to_rgb(OVERWORLD_CRT["ambient_stone"]))

        cols = cls.TILE_CELLS_W
        rows = cls.TILE_CELLS_H
        buf = bytearray(cols * rows * 3)
        pos = 0
        for cy in range(rows):
            b_row = BAYER_8X8[cy & 7]
            row_off = cy * cols
            for cx in range(cols):
                idx = row_off + cx
                v = 0.5 + (f_a[idx] - 0.5) * ca + (f_b[idx] - 0.5) * cb + (f_c[idx] - 0.5) * cc
                density = (v - 0.28) * 1.45
                thr = (b_row[cx & 7] + 0.5) / 64.0
                if density <= thr:
                    buf[pos:pos + 3] = b_bg
                elif v < 0.45:
                    buf[pos:pos + 3] = b_water
                elif v < 0.54:
                    buf[pos:pos + 3] = b_dirt
                elif v < 0.63:
                    buf[pos:pos + 3] = b_grass
                else:
                    buf[pos:pos + 3] = b_stone
                pos += 3
        small = Image.frombytes("RGB", (cols, rows), bytes(buf))
        return small.resize((cols * 2, rows * 2), resample=Image.NEAREST)

    def set_paused(self, paused: bool):
        paused = bool(paused)
        if paused == self._paused:
            return
        self._paused = paused
        if paused:
            self._stop()
        elif _HAS_PIL:
            self._schedule_next()

    def _stop(self):
        if self._after_id is not None:
            try:
                self.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None

    def _schedule_next(self):
        self._stop()
        if self._paused:
            return
        try:
            self._after_id = self.after(100, self._tick)
        except Exception:
            self._after_id = None

    def _tick(self):
        self._after_id = None
        if self._paused:
            return
        try:
            if self.winfo_ismapped() and self.focus_displayof() is not None:
                if self._pil_frames[self._frame_idx] is None and not self._SHARED_BUILD_READY:
                    pass
                else:
                    self._draw_current()
                    self._frame_idx = (self._frame_idx + 1) % self.FRAME_COUNT
        except Exception:
            pass
        self._schedule_next()

    def _draw_current(self):
        if not _HAS_PIL:
            return
        pil_img = self._pil_frames[self._frame_idx]
        if pil_img is None:
            pil_img = self._pil_frames[0]
        if pil_img is None:
            return
        tk_img = self._tk_frames.get(self._frame_idx)
        if tk_img is None and self._pil_frames[self._frame_idx] is not None:
            tk_img = ImageTk.PhotoImage(self._pil_frames[self._frame_idx])
            self._tk_frames[self._frame_idx] = tk_img
        elif tk_img is None:
            tk_img = self._tk_frames.get(0)
            if tk_img is None:
                tk_img = ImageTk.PhotoImage(pil_img)
                self._tk_frames[0] = tk_img

        w = max(_canvas_px(self, "width", self._tile_w), self._tile_w)
        h = max(_canvas_px(self, "height", self._tile_h), self._tile_h)
        self.delete("all")
        for y in range(0, h, self._tile_h):
            for x in range(0, w, self._tile_w):
                self.create_image(x, y, anchor="nw", image=tk_img)
