"""google-workspace setup.py honours the documented --services/--format contract."""

from __future__ import annotations

import importlib.util
import json
import urllib.parse
from pathlib import Path
from unittest.mock import Mock

import pm
import pytest

SETUP_PATH = (
    Path(__file__).resolve().parents[2]
    / "optional-skills/productivity/google-workspace/scripts/setup.py"
)
GMAIL_CALENDAR = {
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/calendar",
}


@pytest.fixture()
def setup_module(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.syspath_prepend(str(SETUP_PATH.parent))
    spec = importlib.util.spec_from_file_location("google_workspace_setup_services", SETUP_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(setup_module, monkeypatch, capsys, *argv):
    """``setup.py <argv> --format json`` as the skill runs it: (exit code, stdout document)."""
    monkeypatch.setattr("sys.argv", ["setup.py", *argv, "--format", "json"])
    with pytest.raises(SystemExit) as exit_info:
        setup_module.main()
    return exit_info.value.code, json.loads(capsys.readouterr().out)


def test_auth_url_json_requests_only_the_chosen_services(setup_module, monkeypatch, capsys, tmp_path):
    pytest.importorskip("google_auth_oauthlib")
    monkeypatch.setattr(pm, "ensure_import", Mock())
    secret = {
        "installed": {
            "client_id": "fake-id.apps.googleusercontent.com",
            "client_secret": "fake-secret",
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": ["http://localhost"],
        }
    }
    setup_module.CLIENT_SECRET_PATH.write_text(json.dumps(secret), encoding="utf-8")

    code, payload = _run(setup_module, monkeypatch, capsys, "--auth-url", "--services", "email,calendar")
    assert code == 0
    query = urllib.parse.parse_qs(urllib.parse.urlparse(payload["auth_url"]).query)
    assert set(query["scope"][0].split()) == GMAIL_CALENDAR
    last_url = tmp_path / "google_oauth_last_url.txt"
    assert last_url.read_text(encoding="utf-8").strip() == payload["auth_url"]

    # A redirect from an older browser tab is refused with a new URL for the same services.
    code, refused = _run(setup_module, monkeypatch, capsys, "--auth-code", "http://localhost:1/?code=x&state=older-tab")
    assert (code, refused["error"]) == (1, "token_exchange_failed")
    fresh = urllib.parse.parse_qs(urllib.parse.urlparse(refused["fresh_auth_url"]).query)
    assert set(fresh["scope"][0].split()) == GMAIL_CALENDAR


def test_check_json_keeps_status_lines_off_stdout(setup_module, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["setup.py", "--check", "--format", "json"])
    with pytest.raises(SystemExit) as exit_info:
        setup_module.main()

    out, err = capsys.readouterr()
    assert exit_info.value.code == 1
    assert json.loads(out)["status"] == "unauthenticated"
    assert "NOT_AUTHENTICATED" in err
