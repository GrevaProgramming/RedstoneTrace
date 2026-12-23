import os
import sys


def get_app_dir() -> str:
    """Return the portable application root directory.

    When running as a PyInstaller frozen executable, returns the directory
    containing RedstoneTrace.exe so data folders (raw_telemetry/, reports/,
    logs/, tools/) live right next to the binary.
    When running from source, returns the repository root (parent of scripts/).
    """
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))


def get_resource_path(rel_path: str) -> str:
    """Resolve a bundled read-only resource (icon.ico, icon.png, etc.)."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        cand = os.path.join(meipass, rel_path)
        if os.path.exists(cand):
            return cand
    return os.path.join(get_app_dir(), rel_path)
