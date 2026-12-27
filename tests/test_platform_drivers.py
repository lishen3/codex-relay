"""Unit tests for Linux vs Windows platform driver separation and Windows UIA specifics."""
from __future__ import annotations

from pathlib import Path
import pytest

from codex_relay.config import RelayConfig
from codex_relay.drivers.base import WindowTarget
from codex_relay.drivers.cua_desktop import _normalize_app_name, _select_input_element
from codex_relay.drivers.factory import create_desktop_driver, resolve_platform
from codex_relay.drivers.linux_cua import LinuxCuaDriver
from codex_relay.drivers.windows_cua import WindowsCuaDriver, windows_cua_search_paths


def test_factory_selects_explicit_linux_and_windows_drivers() -> None:
    cfg = RelayConfig()
    win_driver = create_desktop_driver(cfg, platform_mode="windows")
    lin_driver = create_desktop_driver(cfg, platform_mode="linux")

    assert isinstance(win_driver, WindowsCuaDriver)
    assert win_driver.name == "windows-cua"
    assert win_driver.platform_label == "windows"
    assert win_driver._paste_modifier() == "ctrl"

    assert isinstance(lin_driver, LinuxCuaDriver)
    assert lin_driver.name == "linux-cua"
    assert lin_driver.platform_label == "linux"
    assert lin_driver._paste_modifier() == "ctrl"

    with pytest.raises(ValueError):
        resolve_platform("solaris")


def test_windows_window_matching_strips_exe_and_excludes_edge() -> None:
    class _FakeBridge:
        def call_tool(self, name: str, args: dict) -> dict:
            assert name == "list_windows"
            return {
                "structuredContent": {
                    "windows": [
                        {
                            "pid": 1001,
                            "window_id": 2001,
                            "app_name": "msedge.exe",
                            "title": "ChatGPT - Microsoft Edge",
                        },
                        {
                            "pid": 1002,
                            "window_id": 2002,
                            "app_name": "ChatGPT.exe",
                            "title": "ChatGPT",
                        },
                    ]
                }
            }

    assert _normalize_app_name("ChatGPT.exe") == "chatgpt"
    assert _normalize_app_name("msedge.exe") == "msedge"

    driver = WindowsCuaDriver(RelayConfig())
    driver._bridge = _FakeBridge()  # type: ignore[assignment]
    win = driver.find_window()
    assert win.pid == 1002
    assert win.app_name == "ChatGPT.exe"


def test_windows_uia_edit_and_document_composer_selection_and_retry() -> None:
    calls: list[dict] = []

    class _FakeBridge:
        def call_tool(self, name: str, args: dict) -> dict:
            assert name == "get_window_state"
            calls.append(dict(args))
            if len(calls) == 1:
                return {
                    "structuredContent": {
                        "truncated": True,
                        "elements": [{"element_token": "w1:1", "role": "document", "label": "ChatGPT"}],
                    }
                }
            return {
                "structuredContent": {
                    "truncated": False,
                    "elements": [
                        {
                            "element_token": "w2:5",
                            "role": "document",
                            "label": "ChatGPT",
                            "enabled": True,
                            "frame": {"y": 100},
                        },
                        {
                            "element_token": "w2:88",
                            "role": "edit",
                            "label": "Work with Codex",
                            "enabled": True,
                            "frame": {"y": 940},
                        },
                    ],
                }
            }

    driver = WindowsCuaDriver(RelayConfig())
    driver._bridge = _FakeBridge()  # type: ignore[assignment]
    win = WindowTarget(pid=1002, window_id=2002, app_name="ChatGPT.exe", title="ChatGPT")
    els = driver._read_composer_elements(win)

    assert len(calls) == 2
    assert "edit" in calls[0]["query"]
    assert "document" in calls[1]["query"]
    selected = _select_input_element(els, RelayConfig().input_hints)
    assert selected is not None
    assert selected["element_token"] == "w2:88"


def test_windows_search_paths_includes_localappdata_and_exe_suffix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_app = tmp_path / "LocalAppData"
    cua_exe = local_app / "cua-driver" / "cua-driver.exe"
    cua_exe.parent.mkdir(parents=True)
    cua_exe.write_text("stub", encoding="utf-8")

    monkeypatch.setenv("LOCALAPPDATA", str(local_app))
    monkeypatch.setattr("shutil.which", lambda _: None)
    paths = windows_cua_search_paths("cua-driver")
    assert cua_exe in paths

    driver = WindowsCuaDriver(RelayConfig(cua_driver_bin="cua-driver"))
    assert driver._bridge._resolve_binary() == str(cua_exe)
