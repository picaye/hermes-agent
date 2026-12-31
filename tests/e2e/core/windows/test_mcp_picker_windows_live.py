"""Real native-Windows /mcp selector journey (issue #180942).

This launches the actual classic CLI in a ConPTY.  It deliberately does not
patch sys.platform or the picker: the unfixed Windows input fallback must have
a chance to freeze, and the fixed composer modal must survive real Enter and
Escape key events.  The transcript is written to MCP_JOURNEY_LOG when the CI
lane runs so the before/after evidence is retained as an artifact.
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

        for cycle in range(2):
            offset = len(console.screen)
            console.proc.write("/mcp")
            wait_until(lambda: console.quiet_for(0.2), 10, "the /mcp command to echo")
            console.proc.write("\r")
            wait_until(
                lambda: "MCP servers" in _plain(console.screen[offset:]),
                20,
                "the configured-server selector to render",
            )
            transcript.emit(f"OBSERVE: cycle {cycle + 1} rendered the configured-server selector")

            if cycle == 0:
                # Enter opens the selected server's detail panel without dropping
                # the composer into the raw numbered-input fallback.
                detail_offset = len(console.screen)
                console.proc.write("\r")
                wait_until(
                    lambda: "— MCP server" in _plain(console.screen[detail_offset:]),
                    15,
                    "Enter to open the selected server detail",
                )
                transcript.emit("OBSERVE: Enter opened the selected server detail")
                selector_offset = len(console.screen)
                console.proc.write("\x1b")
                wait_until(
                    lambda: "MCP servers" in _plain(console.screen[selector_offset:]),
                    15,
                    "Escape to return from server detail to the selector",
                )
                transcript.emit("OBSERVE: Escape returned to the configured-server selector")
            else:
                prompt_offset = len(console.screen)
                console.proc.write("\x1b")
                wait_until(
                    lambda: console.quiet_for(0.5) and "❯" in _plain(console.screen[prompt_offset:]),
                    15,
                    "Escape to leave the initial selector and repaint the prompt",
                )
                transcript.emit("OBSERVE: Escape left the initial selector and returned to the prompt")

        console.proc.write("/quit")
        wait_until(lambda: not console.proc.isalive(), 20, "the CLI to quit cleanly")
        transcript.emit("PASS: native /mcp selector opened, Enter/Escape navigated, and CLI exited cleanly")
    except BaseException as exc:
        transcript.fail(f"{type(exc).__name__}: {exc}")
        raise
    finally:
        console.close()
        transcript.close()
