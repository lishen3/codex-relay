"""Windows 10/11 UI Automation (UIA) Codex Desktop driver."""
from __future__ import annotations

import os
from pathlib import Path

from codex_relay.drivers.cua_desktop import CuaDesktopDriver, _CuaMcpBridge


def windows_cua_search_paths(binary_name: str = "cua-driver.exe") -> tuple[Path, ...]:
    """Build standard Windows install locations for cua-driver.exe."""
    exe_name = binary_name if binary_name.lower().endswith(".exe") else f"{binary_name}.exe"
    home = Path.home()
    candidates: list[Path] = [
        home / ".local" / "bin" / exe_name,
        home / ".cargo" / "bin" / exe_name,
    ]
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        base = Path(local_app_data)
        candidates.extend(
            [
                base / "cua-driver" / exe_name,
                base / "Programs" / "cua-driver" / exe_name,
                base / "Microsoft" / "WinGet" / "Links" / exe_name,
            ]
        )
    user_profile = os.environ.get("USERPROFILE", "").strip()
    if user_profile:
        up = Path(user_profile)
        candidates.extend(
            [
                up / "scoop" / "shims" / exe_name,
                up / ".local" / "bin" / exe_name,
            ]
        )
    # Deduplicate preserving order
    unique: list[Path] = []
    for path in candidates:
        if path not in unique:
            unique.append(path)
    return tuple(unique)


class WindowsCuaDriver(CuaDesktopDriver):
    """Windows-specific driver tuned for UIA (Edit/TextBox/Document) and .exe process names."""

    name = "windows-cua"
    platform_label = "windows"
    composer_query_passes = (
        (
            "edit|textbox|entry|text|button|停止|stop|重试|retry|已在另一个应用中打开|open in another",
            8000,
            5000,
        ),
        (
            "edit|textbox|document|entry|停止|stop|重试|retry|已在另一个应用中打开|open in another",
            20000,
            10000,
        ),
    )
    # Windows Electron / WebView2 foreground activation & clipboard settle slightly slower under UIA.
    focus_delay_sec = 0.22
    post_paste_delay_sec = 0.25

    def _build_bridge(self) -> _CuaMcpBridge:
        bin_name = self.config.cua_driver_bin
        exe_variant = bin_name if bin_name.lower().endswith(".exe") else f"{bin_name}.exe"
        extra_names = (exe_variant,) if bin_name != "cua-driver" else (exe_variant, "cua-driver.exe", "cua-driver")
        return _CuaMcpBridge(
            bin_name,
            binary_names=extra_names,
            extra_search_paths=windows_cua_search_paths(exe_variant),
        )

    def _paste_modifier(self) -> str:
        return "ctrl"
