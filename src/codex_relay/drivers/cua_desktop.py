"""Cross-platform Codex Desktop GUI driver powered by cua-driver."""
from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import threading
import time
from typing import Any

from codex_relay.config import RelayConfig
from codex_relay.drivers.base import DriverError, DriverHealth, RelayDriver, WindowTarget


class _CuaMcpBridge:
    """Minimal JSON-RPC 2.0 stdio client for `cua-driver mcp` (zero external deps)."""

    def __init__(self, binary: str, *, startup_timeout_sec: float = 20.0) -> None:
        self.binary = binary
        self.startup_timeout_sec = startup_timeout_sec
        self._proc: subprocess.Popen[bytes] | None = None
        self._lock = threading.Lock()
        self._req_id = 0
        self._initialized = False

    def _resolve_binary(self) -> str:
        resolved = shutil.which(self.binary)
        if resolved:
            return resolved
        fallback = Path.home() / ".local" / "bin" / self.binary
        if fallback.is_file():
            return str(fallback)
        raise DriverError(
            f"cua-driver binary '{self.binary}' not found on PATH or ~/.local/bin. "
            "Install cua-driver first or pass --cua-bin."
        )

    def _ensure_started(self) -> None:
        if self._proc is not None and self._proc.poll() is None and self._initialized:
            return
        exe = self._resolve_binary()
        self._proc = subprocess.Popen(
            [exe, "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=os.environ.copy(),
        )
        init_res = self._rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "codex-relay", "version": "0.1.0"},
            },
            timeout_sec=self.startup_timeout_sec,
        )
        if not isinstance(init_res, dict):
            raise DriverError(f"Unexpected cua-driver initialize response: {init_res!r}")
        self._notify("notifications/initialized", {})
        self._initialized = True

    def _send_line(self, payload: dict[str, Any]) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self._proc.stdin.write(raw)
        self._proc.stdin.flush()

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        self._send_line({"jsonrpc": "2.0", "method": method, "params": params})

    def _rpc(self, method: str, params: dict[str, Any], *, timeout_sec: float = 30.0) -> Any:
        assert self._proc is not None and self._proc.stdout is not None
        self._req_id += 1
        req_id = self._req_id
        self._send_line({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})

        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            line = self._proc.stdout.readline()
            if not line:
                err_tail = ""
                if self._proc.stderr is not None:
                    try:
                        err_tail = self._proc.stderr.read().decode("utf-8", errors="replace")[-600:]
                    except OSError:
                        pass
                raise DriverError(f"cua-driver mcp exited unexpectedly. stderr={err_tail}")
            try:
                msg = json.loads(line.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if msg.get("id") != req_id:
                continue
            if "error" in msg and msg["error"] is not None:
                raise DriverError(f"cua-driver RPC error in {method}: {msg['error']}")
            return msg.get("result")
        raise DriverError(f"cua-driver RPC timed out after {timeout_sec:.1f}s on {method}")

    def call_tool(self, name: str, arguments: dict[str, Any], *, timeout_sec: float = 30.0) -> dict[str, Any]:
        with self._lock:
            self._ensure_started()
            result = self._rpc(
                "tools/call",
                {"name": name, "arguments": arguments},
                timeout_sec=timeout_sec,
            )
        if not isinstance(result, dict):
            raise DriverError(f"Invalid tool result from cua-driver/{name}: {result!r}")
        if result.get("isError"):
            text = _extract_mcp_text(result)
            raise DriverError(f"cua-driver/{name} failed: {text}")
        return result

    def close(self) -> None:
        with self._lock:
            if self._proc is not None:
                try:
                    self._proc.terminate()
                    self._proc.wait(timeout=3.0)
                except Exception:
                    try:
                        self._proc.kill()
                    except Exception:
                        pass
                self._proc = None
            self._initialized = False


def _extract_mcp_text(result: dict[str, Any]) -> str:
    parts: list[str] = []
    for item in result.get("content") or []:
        if isinstance(item, dict) and isinstance(item.get("text"), str):
            parts.append(item["text"])
    return "\n".join(parts).strip()


def _parse_windows_from_result(result: dict[str, Any]) -> list[WindowTarget]:
    structured = result.get("structuredContent")
    windows: list[WindowTarget] = []
    if isinstance(structured, dict) and isinstance(structured.get("windows"), list):
        for w in structured["windows"]:
            if not isinstance(w, dict):
                continue
            pid = w.get("pid")
            wid = w.get("window_id")
            if isinstance(pid, int) and isinstance(wid, int):
                windows.append(
                    WindowTarget(
                        pid=pid,
                        window_id=wid,
                        app_name=str(w.get("app_name") or w.get("app") or ""),
                        title=str(w.get("title") or ""),
                        bounds=dict(w.get("bounds") or {}),
                    )
                )
        return windows

    # Fallback parser for plain text output:
    # window_id=92274721 pid=342688 "ChatGPT" 1867x1314+727+284 app=Chatgpt
    import re

    pattern = re.compile(r'window_id=(\d+)\s+pid=(\d+)\s+"([^"]*)"\s+\S+\s+app=(\S+)')
    for line in _extract_mcp_text(result).splitlines():
        m = pattern.search(line)
        if m:
            windows.append(
                WindowTarget(
                    window_id=int(m.group(1)),
                    pid=int(m.group(2)),
                    title=m.group(3),
                    app_name=m.group(4),
                )
            )
    return windows


def _select_input_element(
    elements: list[dict[str, Any]],
    input_hints: tuple[str, ...],
) -> dict[str, Any] | None:
    """Select the Codex composer input element from structured AT-SPI / UIA elements."""
    lowered_hints = tuple(h.lower() for h in input_hints)
    editable_roles = {"entry", "text", "textbox", "text area", "edit", "combobox"}

    scored: list[tuple[tuple[int, int, int], dict[str, Any]]] = []
    for idx, el in enumerate(elements):
        if not isinstance(el, dict) or not el.get("element_token"):
            continue
        if el.get("enabled") is False:
            continue
        role = str(el.get("role") or "").lower()
        label = str(el.get("label") or "").lower()
        if role not in editable_roles and "entry" not in role and "text" not in role:
            continue
        # Exclude search boxes in sidebars when possible.
        if "search" in label or "搜索" in label:
            continue
        hint_match = 1 if any(h in label for h in lowered_hints) else 0
        is_entry = 1 if role in {"entry", "textbox", "text area"} else 0
        # Composer typically sits near the bottom of the window (higher y / later index).
        frame = el.get("frame") or {}
        y_pos = int(frame.get("y", 0)) if isinstance(frame, dict) else 0
        scored.append(((hint_match, is_entry, y_pos or idx), el))

    if not scored:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)
    return scored[0][1]


def _detect_stop_or_lock_state(elements: list[dict[str, Any]]) -> tuple[bool, str | None]:
    """Check if the Codex UI currently shows a Stop button (busy) or an external lock banner."""
    busy = False
    locked_reason: str | None = None
    for el in elements:
        if not isinstance(el, dict):
            continue
        role = str(el.get("role") or "").lower()
        label = str(el.get("label") or "").strip()
        low = label.lower()
        if "button" in role:
            if low in {"stop", "stop generating", "停止", "停止生成"} or low.startswith("stop "):
                busy = True
            if low in {"重试", "retry"}:
                locked_reason = "Session appears locked by another app (Retry button visible in Codex Desktop)."
        if "已在另一个应用中打开" in label or "open in another app" in low:
            locked_reason = "Session is currently locked by another application in Codex Desktop."
    return busy, locked_reason


class CuaDesktopDriver(RelayDriver):
    """Drives the native Codex Desktop window visibly via cua-driver."""

    name = "cua-desktop"

    def __init__(
        self,
        config: RelayConfig | None = None,
        *,
        session_label: str = "codex-relay",
        delivery_mode: str = "foreground",
    ) -> None:
        self.config = config or RelayConfig()
        self.session_label = session_label
        self.delivery_mode = delivery_mode
        self._bridge = _CuaMcpBridge(self.config.cua_driver_bin)

    def health_check(self) -> DriverHealth:
        try:
            res = self._bridge.call_tool("health_report", {"session": self.session_label})
            text = _extract_mcp_text(res)
            structured = res.get("structuredContent") or {}
            overall = structured.get("overall") if isinstance(structured, dict) else None
            ok = overall in {"ok", "degraded", None} and "failed" not in text.lower()
            win: WindowTarget | None = None
            try:
                win = self.find_window()
            except DriverError:
                win = None
            return DriverHealth(
                ok=ok,
                driver_name=self.name,
                message=text.splitlines()[0] if text else "cua-driver ready",
                window=win,
                details=structured if isinstance(structured, dict) else {},
            )
        except DriverError as exc:
            return DriverHealth(ok=False, driver_name=self.name, message=str(exc))

    def find_window(self, *, title_hint: str | None = None) -> WindowTarget:
        res = self._bridge.call_tool(
            "list_windows",
            {"on_screen_only": True, "session": self.session_label},
        )
        windows = _parse_windows_from_result(res)
        keywords = tuple(k.lower() for k in self.config.app_keywords)
        hint_low = title_hint.lower() if title_hint else None

        candidates: list[tuple[tuple[int, int, int], WindowTarget]] = []
        for w in windows:
            app_low = w.app_name.lower()
            title_low = w.title.lower()
            # Avoid matching browsers titled "Chrome 版 ChatGPT" when native ChatGPT/Codex app exists.
            is_browser = any(b in app_low for b in ("chrome", "firefox", "chromium", "edge", "safari", "brave"))
            matches_kw = any(k in app_low or k in title_low for k in keywords)
            if not matches_kw:
                continue
            hint_score = 1 if (hint_low and (hint_low in title_low or hint_low in app_low)) else 0
            native_score = 0 if is_browser else 1
            exact_app = 1 if app_low in {"chatgpt", "codex"} else 0
            candidates.append(((hint_score, native_score, exact_app), w))

        if not candidates:
            raise DriverError(
                f"No visible Codex/ChatGPT desktop window found (searched keywords={self.config.app_keywords}). "
                "Ensure Codex Desktop is open and not minimized."
            )
        candidates.sort(key=lambda item: item[0], reverse=True)
        return candidates[0][1]

    def _read_composer_elements(self, window: WindowTarget) -> list[dict[str, Any]]:
        passes = (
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
        elements: list[dict[str, Any]] = []
        for idx, (query, timeout_ms, max_elements) in enumerate(passes):
            res = self._bridge.call_tool(
                "get_window_state",
                {
                    "pid": window.pid,
                    "window_id": window.window_id,
                    "include_screenshot": False,
                    "tree_format": "elements",
                    "query": query,
                    "timeout_ms": timeout_ms,
                    "max_elements": max_elements,
                    "session": self.session_label,
                },
            )
            structured = res.get("structuredContent") or {}
            raw = structured.get("elements") if isinstance(structured, dict) else None
            elements = list(raw) if isinstance(raw, list) else []
            truncated = bool(structured.get("truncated")) if isinstance(structured, dict) else False
            busy, locked_reason = _detect_stop_or_lock_state(elements)
            if busy or locked_reason:
                return elements
            if _select_input_element(elements, self.config.input_hints) is not None:
                return elements
            if idx == 0 and not truncated and elements:
                # Retry once with focused query / larger budget in case composer lives deep in a long thread.
                continue
        return elements

    def is_busy(self, *, title_hint: str | None = None) -> bool | None:
        try:
            window = self.find_window(title_hint=title_hint)
            elements = self._read_composer_elements(window)
            busy, _ = _detect_stop_or_lock_state(elements)
            return busy
        except DriverError:
            return None

    def send_prompt(self, prompt: str, *, title_hint: str | None = None) -> WindowTarget:
        clean_prompt = prompt.strip()
        if not clean_prompt:
            raise DriverError("Refusing to send an empty prompt.")

        window = self.find_window(title_hint=title_hint)
        elements = self._read_composer_elements(window)
        busy, locked_reason = _detect_stop_or_lock_state(elements)
        if locked_reason:
            raise DriverError(locked_reason)
        if busy:
            raise DriverError("Codex Desktop is still generating (Stop button visible); refusing to interrupt.")

        input_el = _select_input_element(elements, self.config.input_hints)
        if input_el is None:
            raise DriverError(
                f"Could not locate Codex composer input element in window '{window.title}' (pid={window.pid})."
            )
        token = str(input_el["element_token"])

        previous_clipboard: str | None = None
        if self.config.restore_clipboard:
            try:
                cb_res = self._bridge.call_tool("clipboard_read", {"session": self.session_label})
                sc = cb_res.get("structuredContent")
                if isinstance(sc, dict) and isinstance(sc.get("text"), str):
                    previous_clipboard = sc["text"]
            except DriverError:
                previous_clipboard = None

        paste_mod = "cmd" if platform.system() == "Darwin" else "ctrl"
        try:
            # 1. Place full Unicode / multi-line prompt into clipboard cleanly.
            self._bridge.call_tool("clipboard_write", {"text": clean_prompt, "session": self.session_label})

            # 2. Bring window to front and focus composer element cleanly.
            self._bridge.call_tool(
                "bring_to_front",
                {"pid": window.pid, "window_id": window.window_id, "session": self.session_label},
            )
            time.sleep(0.15)
            self._bridge.call_tool(
                "click",
                {
                    "pid": window.pid,
                    "window_id": window.window_id,
                    "element_token": token,
                    "delivery_mode": self.delivery_mode,
                    "session": self.session_label,
                },
            )
            time.sleep(0.12)

            # 3. Select-all & paste (prevents appending onto stale draft text), then press Enter.
            self._bridge.call_tool(
                "hotkey",
                {
                    "pid": window.pid,
                    "window_id": window.window_id,
                    "keys": [paste_mod, "a"],
                    "delivery_mode": self.delivery_mode,
                    "session": self.session_label,
                },
            )
            time.sleep(0.05)
            self._bridge.call_tool(
                "hotkey",
                {
                    "pid": window.pid,
                    "window_id": window.window_id,
                    "keys": [paste_mod, "v"],
                    "delivery_mode": self.delivery_mode,
                    "session": self.session_label,
                },
            )
            time.sleep(0.20)
            self._bridge.call_tool(
                "press_key",
                {
                    "pid": window.pid,
                    "window_id": window.window_id,
                    "key": "enter",
                    "delivery_mode": self.delivery_mode,
                    "session": self.session_label,
                },
            )
        finally:
            if previous_clipboard is not None:
                time.sleep(0.25)
                try:
                    self._bridge.call_tool(
                        "clipboard_write",
                        {"text": previous_clipboard, "session": self.session_label},
                    )
                except DriverError:
                    pass

        return window

    def close(self) -> None:
        self._bridge.close()
