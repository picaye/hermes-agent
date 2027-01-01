"""DIAGNOSTIC native /mcp picker probe (issue #180942).

Not a pass/fail journey: it drives the real classic CLI under ConPTY and records
exactly what the configured-server modal does after each candidate Enter encoding
("\\r", "\\n", the "1" shortcut). The transcript is written to MCP_JOURNEY_LOG so the
CI lane retains it. Used to decide why the fixed composer modal does not respond to
Enter on the runner before the final journey test is finalised.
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
    def __init__(self, argv, cwd, env):
        from winpty import PtyProcess

        self.proc = PtyProcess.spawn(
            subprocess.list2cmdline(argv), cwd=str(cwd), env=env, dimensions=(40, 160))
        self._chunks: list[str] = []
        self._last = time.monotonic()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        while True:
            try:
                data = self.proc.read(4096)
            except (EOFError, OSError):
                return
            if data:
                self._chunks.append(data)
                self._last = time.monotonic()

    @property
    def screen(self):
        return "".join(self._chunks)

    def quiet_for(self, seconds):
        return bool(self._chunks) and time.monotonic() - self._last >= seconds

    def close(self):
        tree = process_tree(self.proc.pid)
        try:
            self.proc.terminate(force=True)
        except Exception:
            pass
        kill_tree(tree)


class _Transcript:
    def __init__(self, path):
        self.path = path
        self.handle = path.open("w", encoding="utf-8", errors="replace")

    def emit(self, message):
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        line = f"{stamp} {message}"
        self.handle.write(line + "\n")
        self.handle.flush()
        print(line, flush=True)

    def close(self):
        self.handle.close()


def _delta(console, start):
    return _plain(console.screen[start:])


def _settle(console, seconds: float) -> None:
    """Wait until the console has been quiet for at least ``seconds``."""
    deadline = time.monotonic() + seconds + 5
    while time.monotonic() < deadline:
        if console.quiet_for(seconds):
            return
        time.sleep(0.05)


def test_mcp_picker_enter_diagnostic(tmp_path: Path) -> None:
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
    console = _Console(hermes_argv("chat"), home.project,
                       home.env({"TERM": "xterm-256color", "NO_COLOR": "1"}))
    try:
        transcript.emit(f"platform={sys.platform} python={sys.version.split()[0]}")
        wait_until(lambda: console.quiet_for(2.0), 120, "the classic CLI prompt to appear")
        transcript.emit("OBSERVE: classic CLI is ready at the prompt")

        offset = len(console.screen)
        console.proc.write("/mcp")
        wait_until(lambda: console.quiet_for(0.2), 10, "the /mcp command to echo")
        console.proc.write("\r")
        wait_until(lambda: "MCP servers" in _delta(console, offset), 20,
                   "the configured-server selector to render")
        transcript.emit("OBSERVE: selector rendered")

        # Try each candidate Enter encoding; report whether the detail panel opens.
        for label, key in (("CR", "\r"), ("LF", "\n"), ("digit1", "1")):
            before = len(console.screen)
            console.proc.write(key)
            opened = False
            try:
                wait_until(lambda: "— MCP server" in _delta(console, before), 8,
                           f"detail via {label}")
                opened = True
            except AssertionError:
                pass
            tail = _delta(console, before)[-1200:]
            transcript.emit(f"OBSERVE: after {label} detail_opened={opened}")
            transcript.emit(f"DELTA[{label}]:\n{tail}")
            if opened:
                break

        # Try Escape back toward the selector/prompt for completeness.
        console.proc.write("\x1b")
        _settle(console, 1.0)
        transcript.emit(f"OBSERVE: after ESC screen_tail:\n{_delta(console, max(0, len(console.screen)-1500))}")
        transcript.emit("DIAGNOSTIC DONE")
    except BaseException as exc:
        transcript.emit(f"ERROR: {type(exc).__name__}: {exc}")
        transcript.emit(f"FULL SCREEN TAIL:\n{_plain(console.screen)[-6000:]}")
        raise
    finally:
        console.close()
        transcript.close()
