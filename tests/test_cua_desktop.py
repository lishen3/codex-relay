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
