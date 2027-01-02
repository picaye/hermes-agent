"""Real native-Windows /mcp selector journey (issue #180942).

This launches the actual classic CLI in a ConPTY.  It deliberately does not
patch sys.platform or the picker: the unfixed Windows input fallback must have
a chance to freeze, and the fixed composer modal must survive real Enter and
Escape key events.  The transcript is written to MCP_JOURNEY_LOG when the CI
lane runs so the before/after evidence is retained as an artifact.

Journey: /mcp -> configured-server selector -> Enter opens the selected server
detail -> Escape back to the selector -> Escape back to the chat prompt ->
/quit exits cleanly.  The selector render is retried because the first ConPTY
paint on a fresh runner is occasionally slow/blank; the retry re-arms /mcp.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from tests.e2e.core.windows._helpers import (
    hermes_argv,
    kill_tree,
    make_home,
    process_tree,
    wait_until,
)

pytestmark = [pytest.mark.platforms("windows"), pytest.mark.integration]

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")


def _plain(screen: str) -> str:
    return _ANSI.sub("", screen).replace("\r", "")


def _detail_open(raw: str) -> bool:
    """The server detail panel is identified by its Status/View tools rows.

    The modal title ("… — MCP server") is repainted by the composer and can be
    garbled in the raw ConPTY stream, so the stable rows are the reliable signal.
    """
    plain = _plain(raw)
    return "Status:" in plain and "View tools" in plain


def _selector_open(raw: str) -> bool:
    """The configured-server selector is identified by its server row and hint row.

    The modal title is repainted by the composer and can be garbled in the raw
    ConPTY stream, so the stable rows are the reliable signal.
    """
    plain = _plain(raw)
    return "windowsdemo" in plain and "Type 1/2/3" in plain


class _Console:
    """A real ConPTY running Hermes, with a thread draining its output."""

    def __init__(self, argv: list[str], cwd: Path, env: dict[str, str]) -> None:
        from winpty import PtyProcess

        self.proc = PtyProcess.spawn(
            subprocess.list2cmdline(argv),
            cwd=str(cwd),
            env=env,
            dimensions=(40, 160),
        )
        self._chunks: list[str] = []
        self._last = time.monotonic()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        while True:
            try:
                data = self.proc.read(4096)
            except (EOFError, OSError):
                return
            if data:
                self._chunks.append(data)
                self._last = time.monotonic()

    @property
    def screen(self) -> str:
        return "".join(self._chunks)

    def dump_raw(self, path: Path) -> None:
        """Persist the raw ConPTY byte stream so a terminal emulator can replay it."""
        path.write_text(self.screen, encoding="utf-8", errors="replace")

    def quiet_for(self, seconds: float) -> bool:
        return bool(self._chunks) and time.monotonic() - self._last >= seconds

    def close(self) -> None:
        tree = process_tree(self.proc.pid)
        try:
            self.proc.terminate(force=True)
        except Exception:
            pass
        kill_tree(tree)


class _Transcript:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.handle = path.open("w", encoding="utf-8", errors="replace")

    def emit(self, message: str) -> None:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        line = f"{stamp} {message}"
        self.handle.write(line + "\n")
        self.handle.flush()
        print(line, flush=True)

    def fail(self, message: str) -> None:
        self.emit(f"FAIL: {message}")
        self.emit("TRANSCRIPT TAIL:\n" + _plain(self.console.screen)[-5000:])

    def close(self) -> None:
        self.handle.close()


def _render_selector(console: _Console) -> bool:
    """Type /mcp and wait for the configured-server selector.

    The first ConPTY paint on a fresh runner is occasionally slow/blank, so
    retry a couple of times: dismiss any half-open modal with Escape, then
    re-arm /mcp.  Returns True once the selector is on screen.
    """
    for attempt in range(3):
        offset = len(console.screen)
        console.proc.write("/mcp")
        wait_until(lambda: console.quiet_for(0.2), 10, "the /mcp command to echo")
        console.proc.write("\r")
        try:
            wait_until(
                lambda: _selector_open(console.screen[offset:]),
                25,
                "the configured-server selector to render",
            )
            return True
        except AssertionError:
            if attempt < 2:
                console.proc.write("\x1b")
                console.proc.write("\x1b")
                wait_until(lambda: console.quiet_for(0.5), 10, "console to settle")
    return False


def test_native_mcp_picker_opens_and_escapes(tmp_path: Path) -> None:
    log_path = Path(os.environ.get("MCP_JOURNEY_LOG", str(tmp_path / "mcp-picker-journey.log")))
    transcript = _Transcript(log_path)
    home = make_home(
        tmp_path,
        "http://127.0.0.1:1",
        extra_config=(
            "mcp_servers:\n"
            "  windowsdemo:\n"
            "    command: python\n"
            "    args: ['-c', 'pass']\n"
        ),
    )
    console = _Console(
        hermes_argv("chat"),
        home.project,
        home.env({"TERM": "xterm-256color", "NO_COLOR": "1"}),
    )
    transcript.console = console
    try:
        transcript.emit(f"platform={sys.platform} python={sys.version.split()[0]} argv={hermes_argv('chat')!r}")
        wait_until(lambda: console.quiet_for(2.0), 120, "the classic CLI prompt to appear")
        transcript.emit("OBSERVE: classic CLI is ready at the prompt")

        # 1) /mcp opens the configured-server selector (retry a flaky first paint).
        if not _render_selector(console):
            raise AssertionError("the configured-server selector never rendered after retries")
        transcript.emit("OBSERVE: rendered the configured-server selector")

        # 2) Enter opens the selected server's detail panel without dropping the
        #    composer into the raw numbered-input fallback.  The ConPTY repaint on a
        #    fresh runner can leave the modal painted but not yet interactive, so
        #    settle before Enter and re-arm /mcp once if the first Enter is swallowed.
        wait_until(lambda: console.quiet_for(0.5), 10, "the selector to settle")
        detail_offset = len(console.screen)
        console.proc.write("\r")
        try:
            wait_until(
                lambda: _detail_open(console.screen[detail_offset:]),
                20,
                "Enter to open the selected server detail",
            )
        except AssertionError:
            transcript.emit("RETRY: Enter did not open the detail; dismissing and re-arming /mcp")
            console.proc.write("\x1b")
            wait_until(lambda: console.quiet_for(0.5), 10, "console to settle")
            if not _render_selector(console):
                raise
            wait_until(lambda: console.quiet_for(0.5), 10, "the selector to settle")
            detail_offset = len(console.screen)
            console.proc.write("\r")
            wait_until(
                lambda: _detail_open(console.screen[detail_offset:]),
                20,
                "Enter to open the selected server detail (after re-arm)",
            )
        transcript.emit("OBSERVE: Enter opened the selected server detail")
        detail_frame = _plain(console.screen[detail_offset:])
        transcript.emit("DELTA[CR]:\n" + detail_frame[-2500:])
        if "Status:" not in detail_frame or "View tools" not in detail_frame:
            raise AssertionError("the server detail panel did not render its Status/View tools rows")

        # 3) Escape returns from the detail to the selector.
        selector_offset = len(console.screen)
        console.proc.write("\x1b")
        wait_until(
            lambda: _selector_open(console.screen[selector_offset:]),
            15,
            "Escape to return from server detail to the selector",
        )
        transcript.emit("OBSERVE: Escape returned to the configured-server selector")
        wait_until(lambda: console.quiet_for(0.5), 10, "the selector to settle")
        selector_frame = _plain(console.screen[selector_offset:])
        transcript.emit("DELTA[ESC-detail]:\n" + selector_frame[-2500:])
        if "windowsdemo" not in selector_frame or "Type 1/2/3" not in selector_frame:
            raise AssertionError("Escape did not repaint the configured-server selector cleanly")

        # 4) Escape leaves the selector and repaints the chat prompt.
        prompt_offset = len(console.screen)
        console.proc.write("\x1b")
        wait_until(
            lambda: console.quiet_for(0.5) and "❯" in _plain(console.screen[prompt_offset:]),
            15,
            "Escape to leave the selector and repaint the prompt",
        )
        transcript.emit("OBSERVE: Escape left the selector and returned to the prompt")

        # 5) /quit exits cleanly.
        console.proc.write("/quit")
        wait_until(lambda: not console.proc.isalive(), 20, "the CLI to quit cleanly")
        transcript.emit("OBSERVE: /quit exited the CLI cleanly")

        # Persist the raw ConPTY stream so the transcript can be replayed through a
        # terminal emulator; ANSI-stripping alone concatenates overlapping repaints.
        console.dump_raw(Path(os.environ.get("MCP_JOURNEY_LOG", str(tmp_path / "mcp-picker-journey.log"))).with_name("mcp-picker-journey.raw"))

        # No garbled output: the captured screen must be clean UTF-8 text.
        plain = _plain(console.screen)
        if "\ufffd" in plain:
            raise AssertionError("garbled output detected (replacement characters)")
        transcript.emit("PASS: native /mcp selector opened, Enter/Escape navigated, CLI exited cleanly, output clean")
    except BaseException as exc:
        transcript.fail(f"{type(exc).__name__}: {exc}")
        raise
    finally:
        console.close()
        transcript.close()
