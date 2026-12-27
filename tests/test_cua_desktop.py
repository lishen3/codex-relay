"""Unit tests for CuaDesktopDriver window/element selection and safety guards."""
from __future__ import annotations

from codex_relay.config import RelayConfig
from codex_relay.drivers.cua_desktop import (
    _detect_stop_or_lock_state,
    _parse_windows_from_result,
    _select_input_element,
)


def test_parse_windows_text_fallback() -> None:
    res = {
        "content": [
            {
                "type": "text",
                "text": (
                    'Found 2 windows:\n'
                    '  window_id=102760451 pid=327735 "Chrome 版 ChatGPT - Google Chrome" 1799x1138+625+407 app=Google-chrome\n'
                    '  window_id=92274721 pid=342688 "ChatGPT" 1867x1314+727+284 app=Chatgpt\n'
                ),
            }
        ]
    }
    windows = _parse_windows_from_result(res)
    assert len(windows) == 2
    assert windows[1].window_id == 92274721
    assert windows[1].pid == 342688
    assert windows[1].app_name == "Chatgpt"


def test_select_input_element_prefers_codex_composer_over_search() -> None:
    cfg = RelayConfig()
    elements = [
        {"element_token": "s00000001:10", "role": "entry", "label": "搜索会话", "enabled": True, "frame": {"y": 40}},
        {"element_token": "s00000001:557", "role": "entry", "label": "和 Codex 一起工作", "enabled": True, "frame": {"y": 1180}},
    ]
    chosen = _select_input_element(elements, cfg.input_hints)
    assert chosen is not None
    assert chosen["element_token"] == "s00000001:557"


def test_detect_stop_and_lock_guardrails() -> None:
    busy, locked = _detect_stop_or_lock_state(
        [{"role": "push button", "label": "停止生成"}, {"role": "entry", "label": "和 Codex 一起工作"}]
    )
    assert busy is True
    assert locked is None

    busy2, locked2 = _detect_stop_or_lock_state(
        [{"role": "push button", "label": "重试"}, {"role": "section", "label": "已在另一个应用中打开"}]
    )
    assert busy2 is False
    assert locked2 is not None


def test_read_composer_elements_retries_on_truncated_long_chat() -> None:
    from codex_relay.drivers.base import WindowTarget
    from codex_relay.drivers.cua_desktop import CuaDesktopDriver

    calls: list[dict] = []

    class _FakeBridge:
        def call_tool(self, name: str, args: dict) -> dict:
            assert name == "get_window_state"
            calls.append(dict(args))
            if len(calls) == 1:
                return {
                    "structuredContent": {
                        "truncated": True,
                        "elements": [{"element_token": "s1:1", "role": "section", "label": "old msg"}],
                    }
                }
            return {
                "structuredContent": {
                    "truncated": False,
                    "elements": [
                        {
                            "element_token": "s2:1013",
                            "role": "entry",
                            "label": "和 Codex 一起工作",
                            "enabled": True,
                            "frame": {"y": 1285},
                        }
                    ],
                }
            }

    driver = CuaDesktopDriver(RelayConfig())
    driver._bridge = _FakeBridge()  # type: ignore[assignment]
    win = WindowTarget(pid=123, window_id=456, app_name="Chatgpt", title="ChatGPT")
    els = driver._read_composer_elements(win)
    assert len(calls) == 2
    assert calls[0]["timeout_ms"] == 8000
    assert calls[0]["max_elements"] == 5000
    assert calls[1]["timeout_ms"] == 20000
    assert calls[1]["max_elements"] == 10000
    selected = _select_input_element(els, RelayConfig().input_hints)
    assert selected is not None
    assert selected["element_token"] == "s2:1013"
