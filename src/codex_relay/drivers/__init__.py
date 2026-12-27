"""Desktop and mock drivers for codex-relay (Linux & Windows separated)."""
from codex_relay.drivers.base import DriverError, DriverHealth, RelayDriver, WindowTarget
from codex_relay.drivers.cua_desktop import CuaDesktopDriver
from codex_relay.drivers.factory import create_desktop_driver, resolve_platform
from codex_relay.drivers.linux_cua import LinuxCuaDriver
from codex_relay.drivers.mock import MockDesktopDriver
from codex_relay.drivers.windows_cua import WindowsCuaDriver

__all__ = [
    "CuaDesktopDriver",
    "DriverError",
    "DriverHealth",
    "LinuxCuaDriver",
    "MockDesktopDriver",
    "RelayDriver",
    "WindowTarget",
    "WindowsCuaDriver",
    "create_desktop_driver",
    "resolve_platform",
]
