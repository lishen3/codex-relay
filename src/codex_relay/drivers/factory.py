"""Platform detection and desktop driver factory (Linux vs Windows)."""
from __future__ import annotations

import platform

from codex_relay.config import RelayConfig
from codex_relay.drivers.cua_desktop import CuaDesktopDriver
from codex_relay.drivers.linux_cua import LinuxCuaDriver
from codex_relay.drivers.windows_cua import WindowsCuaDriver


VALID_PLATFORMS = ("auto", "linux", "windows")


def resolve_platform(platform_mode: str | None = None) -> str:
    """Resolve explicit platform override or detect the current host OS."""
    raw = (platform_mode or "auto").strip().lower()
    if raw not in VALID_PLATFORMS:
        raise ValueError(f"Unsupported platform '{platform_mode}'; expected one of {VALID_PLATFORMS}.")
    if raw != "auto":
        return raw
    sys_name = platform.system().lower()
    if sys_name == "windows":
        return "windows"
    if sys_name == "linux":
        return "linux"
    return sys_name or "generic"


def create_desktop_driver(
    config: RelayConfig | None = None,
    *,
    platform_mode: str | None = None,
    session_label: str = "codex-relay",
    delivery_mode: str = "foreground",
) -> CuaDesktopDriver:
    """Instantiate the platform-appropriate Codex Desktop driver."""
    cfg = config or RelayConfig()
    resolved = resolve_platform(platform_mode or cfg.platform_mode)
    if resolved == "windows":
        return WindowsCuaDriver(cfg, session_label=session_label, delivery_mode=delivery_mode)
    if resolved == "linux":
        return LinuxCuaDriver(cfg, session_label=session_label, delivery_mode=delivery_mode)
    return CuaDesktopDriver(cfg, session_label=session_label, delivery_mode=delivery_mode)
