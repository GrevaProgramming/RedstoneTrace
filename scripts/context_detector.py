"""
Valinor Diagnostics - External Game Context Detection (Phase 13)

Observes external OS window states (foreground PID, window visibility, minimization,
title, and geometry) completely out-of-process via Windows Win32 APIs.

Strict Invariants:
1. READ-ONLY: Never injects into Minecraft, hooks OpenGL/DXGI, or alters any game binaries/configs.
2. HONEST PROVENANCE: Every observation contains timestamp, value, confidence, and source provenance.
3. NO CIRCULAR REASONING: Game context is NEVER inferred from frame rate, frame time, GPU %, or CPU %.
4. REALISTIC SIGNAL BOUNDARIES: Windows cannot externally detect in-game inventory vs pause screens
   without in-process code. Thus game_state is ACTIVE_GAMEPLAY when focused/visible,
   or UNKNOWN / UNAVAILABLE when ambiguous.
"""

import time
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, asdict
from enum import Enum
from typing import Dict, List, Optional, Any, Tuple


class WindowState(Enum):
    FOREGROUND = "FOREGROUND"
    BACKGROUND = "BACKGROUND"
    MINIMIZED = "MINIMIZED"
    HIDDEN = "HIDDEN"
    NOT_FOUND = "NOT_FOUND"
    UNKNOWN = "UNKNOWN"


class FocusState(Enum):
    FOCUSED = "FOCUSED"
    UNFOCUSED = "UNFOCUSED"
    UNKNOWN = "UNKNOWN"


class GameState(Enum):
    ACTIVE_GAMEPLAY = "ACTIVE_GAMEPLAY"
    UNFOCUSED_IDLE = "UNFOCUSED_IDLE"
    UNKNOWN = "UNKNOWN"
    UNAVAILABLE = "UNAVAILABLE"


@dataclass
class WindowContextSnapshot:
    timestamp_mono: float
    target_pid: Optional[int]
    minecraft_focused: bool
    window_state: str  # FOREGROUND, BACKGROUND, MINIMIZED, HIDDEN, NOT_FOUND, UNKNOWN
    game_state: str    # ACTIVE_GAMEPLAY, UNFOCUSED_IDLE, UNKNOWN, UNAVAILABLE
    window_handle: int
    foreground_pid: Optional[int]
    window_title: str
    is_visible: bool
    is_minimized: bool
    window_rect: Optional[Dict[str, int]]
    confidence: str    # HIGH, MEDIUM, LOW
    source: str = "external_win32_window_observation"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class ContextDetector:
    """
    Externally queries the interactive desktop to track the window state of the target Minecraft PID.
    Handles thread desktop switching seamlessly when executed from secondary service/tooling desktop stations.
    """
    _WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def __init__(self, target_pid: Optional[int] = None):
        self.target_pid = target_pid
        self._user32 = ctypes.windll.user32
        self._default_desktop_handle = None
        self._configure_win32_types()
        self._init_desktop()

    def _configure_win32_types(self):
        """Sets explicit 64-bit safe argtypes/restype on Win32 calls (best-effort for mocked stubs)."""
        specs = {
            'OpenDesktopW': ([wintypes.LPCWSTR, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
            'SetThreadDesktop': ([wintypes.HANDLE], wintypes.BOOL),
            'CloseDesktop': ([wintypes.HANDLE], wintypes.BOOL),
            'GetForegroundWindow': ([], wintypes.HWND),
            'GetWindowThreadProcessId': ([wintypes.HWND, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD),
            'GetWindowTextLengthW': ([wintypes.HWND], ctypes.c_int),
            'GetWindowTextW': ([wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
            'GetWindowRect': ([wintypes.HWND, ctypes.POINTER(wintypes.RECT)], wintypes.BOOL),
            'IsIconic': ([wintypes.HWND], wintypes.BOOL),
            'IsWindowVisible': ([wintypes.HWND], wintypes.BOOL),
            'EnumWindows': ([self._WNDENUMPROC, wintypes.LPARAM], wintypes.BOOL),
        }
        for fn_name, (argtypes, restype) in specs.items():
            try:
                fn = getattr(self._user32, fn_name, None)
                if fn is not None:
                    fn.argtypes = argtypes
                    fn.restype = restype
            except Exception:
                pass

    def _init_desktop(self):
        """Attaches to default interactive desktop if running in an isolated window station/desktop."""
        try:
            GENERIC_ALL = 0x10000000
            hdesk = self._user32.OpenDesktopW("default", 0, False, GENERIC_ALL)
            if hdesk:
                self._default_desktop_handle = hdesk
                self._user32.SetThreadDesktop(hdesk)
        except Exception:
            pass

    def _ensure_desktop(self):
        if self._default_desktop_handle:
            try:
                self._user32.SetThreadDesktop(self._default_desktop_handle)
            except Exception:
                pass

    def close(self):
        """Releases any opened Win32 desktop handle to avoid kernel handle leaks."""
        hdesk = getattr(self, '_default_desktop_handle', None)
        if hdesk:
            self._default_desktop_handle = None
            try:
                self._user32.CloseDesktop(hdesk)
            except Exception:
                pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def __del__(self):
        self.close()

    def query_context(self, target_pid: Optional[int] = None) -> WindowContextSnapshot:
        """
        Samples the current window state of target_pid with zero process intrusion.
        """
        pid_to_check = target_pid if target_pid is not None else self.target_pid
        now_mono = time.monotonic()

        self._ensure_desktop()

        # 1. Query foreground window
        fg_hwnd = self._user32.GetForegroundWindow()
        fg_pid = wintypes.DWORD()
        if fg_hwnd:
            self._user32.GetWindowThreadProcessId(fg_hwnd, ctypes.byref(fg_pid))
            fg_pid_val = fg_pid.value
        else:
            fg_pid_val = None

        if not pid_to_check:
            return WindowContextSnapshot(
                timestamp_mono=now_mono,
                target_pid=None,
                minecraft_focused=False,
                window_state=WindowState.UNKNOWN.value,
                game_state=GameState.UNKNOWN.value,
                window_handle=0,
                foreground_pid=fg_pid_val,
                window_title="",
                is_visible=False,
                is_minimized=False,
                window_rect=None,
                confidence="LOW"
            )

        # 2. Enumerate visible windows belonging to target_pid
        matching_windows = self._find_process_windows(pid_to_check)

        if not matching_windows:
            return WindowContextSnapshot(
                timestamp_mono=now_mono,
                target_pid=pid_to_check,
                minecraft_focused=(fg_pid_val == pid_to_check),
                window_state=WindowState.NOT_FOUND.value,
                game_state=GameState.UNKNOWN.value,
                window_handle=0,
                foreground_pid=fg_pid_val,
                window_title="",
                is_visible=False,
                is_minimized=False,
                window_rect=None,
                confidence="MEDIUM"
            )

        # Select primary top-level window (prefer foreground if owned, or largest/first)
        main_win = None
        for w in matching_windows:
            if w['hwnd'] == fg_hwnd:
                main_win = w
                break
        if not main_win:
            main_win = matching_windows[0]

        is_focused = (fg_pid_val == pid_to_check and fg_hwnd == main_win['hwnd'])
        is_minimized = main_win['is_minimized']
        is_visible = main_win['is_visible']

        # Determine window_state
        if is_minimized:
            win_state = WindowState.MINIMIZED.value
        elif not is_visible:
            win_state = WindowState.HIDDEN.value
        elif is_focused:
            win_state = WindowState.FOREGROUND.value
        else:
            win_state = WindowState.BACKGROUND.value

        # Determine gameplay state
        # Strictly avoiding circular reasoning:
        # If focused and visible -> ACTIVE_GAMEPLAY (confidence HIGH)
        # If background or minimized -> UNFOCUSED_IDLE (confidence HIGH)
        # Detailed internal GUI state (e.g. inventory vs pause) is UNAVAILABLE externally without hooks.
        if is_focused and is_visible and not is_minimized:
            g_state = GameState.ACTIVE_GAMEPLAY.value
            conf = "HIGH"
        elif not is_focused:
            g_state = GameState.UNFOCUSED_IDLE.value
            conf = "HIGH"
        else:
            g_state = GameState.UNKNOWN.value
            conf = "MEDIUM"

        return WindowContextSnapshot(
            timestamp_mono=now_mono,
            target_pid=pid_to_check,
            minecraft_focused=is_focused,
            window_state=win_state,
            game_state=g_state,
            window_handle=main_win['hwnd'],
            foreground_pid=fg_pid_val,
            window_title=main_win['title'],
            is_visible=is_visible,
            is_minimized=is_minimized,
            window_rect=main_win['rect'],
            confidence=conf
        )

    def _find_process_windows(self, target_pid: int) -> List[Dict[str, Any]]:
        results = []

        @self._WNDENUMPROC
        def enum_cb(hwnd, lparam):
            pid = wintypes.DWORD()
            self._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value == target_pid:
                # Check visibility / title
                length = self._user32.GetWindowTextLengthW(hwnd)
                buf = ctypes.create_unicode_buffer(length + 1)
                if length > 0:
                    self._user32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value

                # Get rect
                rect = wintypes.RECT()
                self._user32.GetWindowRect(hwnd, ctypes.byref(rect))
                w_rect = {
                    'left': rect.left,
                    'top': rect.top,
                    'right': rect.right,
                    'bottom': rect.bottom,
                    'width': rect.right - rect.left,
                    'height': rect.bottom - rect.top
                }

                is_min = bool(self._user32.IsIconic(hwnd))
                is_vis = bool(self._user32.IsWindowVisible(hwnd))

                # Include windows that either have a title or are visible
                if title or (is_vis and w_rect['width'] > 100 and w_rect['height'] > 100):
                    results.append({
                        'hwnd': int(hwnd or 0),
                        'title': title,
                        'is_minimized': is_min,
                        'is_visible': is_vis,
                        'rect': w_rect
                    })
            return True

        self._user32.EnumWindows(enum_cb, 0)
        return results


FOCUS_SETTLE_WINDOW_S = 2.8

# Observed in 5 consecutive Deep captures (and 2 Standard captures): the first seconds after a
# capture starts contain a burst of >=100 ms intervals (present-mode switch, JFR attach/warm-up,
# class loading) that does not recur afterwards. Standard bursts ended within ~6 s, Deep within ~12 s.
CAPTURE_WARMUP_DEEP_S = 12.0
CAPTURE_WARMUP_STANDARD_S = 6.0
CAPTURE_WARMUP_MIN_DURATION_FACTOR = 3.0   # only split when the capture is at least 3x the warm-up
CAPTURE_WARMUP_MIN_STEADY_FRAMES = 100


def capture_warmup_seconds(mode: Optional[str]) -> float:
    """Warm-up window length for a capture mode. Unknown modes get no warm-up split."""
    m = str(mode or "").strip().lower()
    if m == "deep":
        return CAPTURE_WARMUP_DEEP_S
    if m == "standard":
        return CAPTURE_WARMUP_STANDARD_S
    return 0.0


def split_capture_warmup(
    active_frames: List[Dict[str, Any]],
    all_frames: List[Dict[str, Any]],
    mode: Optional[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], float]:
    """
    Separates the start-of-capture warm-up window from the steady-state population.
    Returns (steady_frames, warmup_frames, warmup_s_applied). `warmup_s_applied` is 0.0 when no
    split was performed (unknown mode, capture too short, or too few steady frames would remain).
    """
    warmup_s = capture_warmup_seconds(mode)
    if warmup_s <= 0.0 or not active_frames or not all_frames:
        return list(active_frames), [], 0.0
    stamps = [float(f['timestamp']) for f in all_frames if isinstance(f.get('timestamp'), (int, float))]
    if not stamps:
        return list(active_frames), [], 0.0
    t0, t1 = min(stamps), max(stamps)
    if (t1 - t0) < warmup_s * CAPTURE_WARMUP_MIN_DURATION_FACTOR:
        return list(active_frames), [], 0.0
    warmup = [f for f in active_frames if (float(f.get('timestamp') or 0.0) - t0) < warmup_s]
    steady = [f for f in active_frames if (float(f.get('timestamp') or 0.0) - t0) >= warmup_s]
    if len(steady) < CAPTURE_WARMUP_MIN_STEADY_FRAMES:
        return list(active_frames), [], 0.0
    return steady, warmup, warmup_s


def split_gameplay_and_unfocused_frames(
    frames: List[Dict[str, Any]],
    focus_settle_window_s: float = FOCUS_SETTLE_WINDOW_S,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Splits captured VALID frame records into:
    - active_gameplay_frames: focused ACTIVE_GAMEPLAY frames outside the post-Alt+Tab settling window
    - unfocused_frames: frames where Minecraft was UNFOCUSED_IDLE / unfocused
    - focus_transition_frames: ACTIVE_GAMEPLAY frames within `focus_settle_window_s` right after
      leaving UNFOCUSED_IDLE while DWM flip model and unfocused FPS caps ramp back to normal.
    Frames with missing context default to active gameplay (for legacy synthetic streams);
    frames with non-active/non-unfocused states (e.g. UNKNOWN) are excluded from all three.
    """
    ordered = sorted(frames, key=lambda f: float(f.get('timestamp') or 0.0))
    active: List[Dict[str, Any]] = []
    unfocused: List[Dict[str, Any]] = []
    transition: List[Dict[str, Any]] = []
    last_unfocused_ts: Optional[float] = None

    for f in ordered:
        ctx = f.get('context') or {}
        g_state = ctx.get('game_state')
        focused = ctx.get('minecraft_focused')
        ts = f.get('timestamp')

        if focused is False or g_state == GameState.UNFOCUSED_IDLE.value:
            unfocused.append(f)
            if isinstance(ts, (int, float)):
                last_unfocused_ts = float(ts)
            continue

        is_active_ctx = (g_state in (None, GameState.ACTIVE_GAMEPLAY.value)) and (focused is not False)
        if not is_active_ctx:
            continue

        if (
            focus_settle_window_s > 0.0
            and last_unfocused_ts is not None
            and isinstance(ts, (int, float))
            and (float(ts) - last_unfocused_ts) <= focus_settle_window_s
        ):
            transition.append(f)
            continue

        if f.get('quality') == 'VALID' and isinstance(f.get('frame_time_ms'), (int, float)) and f['frame_time_ms'] > 0:
            active.append(f)

    return active, unfocused, transition
