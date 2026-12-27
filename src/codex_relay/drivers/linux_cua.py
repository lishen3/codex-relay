"""Linux X11 / AT-SPI2 Codex Desktop driver."""
from __future__ import annotations

from pathlib import Path

from codex_relay.drivers.cua_desktop import CuaDesktopDriver, _CuaMcpBridge


class LinuxCuaDriver(CuaDesktopDriver):
    """Linux-specific driver tuned for X11 + AT-SPI2 Electron accessibility trees."""

    name = "linux-cua"
    platform_label = "linux"
    composer_query_passes = (
        (
            "entry|text|button|停止|stop|重试|retry|已在另一个应用中打开|open in another",
            8000,
            5000,
        ),
        (
            "entry|停止|stop|重试|retry|已在另一个应用中打开|open in another",
            20000,
            10000,
        ),
    )

    def _build_bridge(self) -> _CuaMcpBridge:
        home = Path.home()
        return _CuaMcpBridge(
            self.config.cua_driver_bin,
            binary_names=("cua-driver",),
            extra_search_paths=(
                home / ".local" / "bin" / "cua-driver",
                home / ".cargo" / "bin" / "cua-driver",
                Path("/usr/local/bin/cua-driver"),
            ),
        )

    def _paste_modifier(self) -> str:
        return "ctrl"
