"""Masking for a URL a person typed and Hermes prints back (plugin and skill installs)."""

from __future__ import annotations

import re

from agent.redact import _STRICT_URL_PARAM_RE, _is_sensitive_url_param

_URL_PASSWORD_RE = re.compile(r"(://[^/\s?#@:\"]*:)[^/\s?#\"]+@")
_HTTP_USERINFO_RE = re.compile(r"(https?://)[^/\s?#\"]+@", re.IGNORECASE)


def mask_url_credentials(text: str) -> str:
    """*text* with only its URLs' credentials masked: any http(s) userinfo (a bare token looks like a
    username there), another scheme's password (``ssh://git@host`` stays), and credential-named query
    params. For display: the caller keeps the real URL for fetching."""
    if "://" not in text:
        return text
    text = _HTTP_USERINFO_RE.sub(r"\1***@", _URL_PASSWORD_RE.sub(r"\1***@", text))
    return _STRICT_URL_PARAM_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}=***"
        if _is_sensitive_url_param(m.group(2)) or m.group(2) == "rlkey"  # Dropbox's shared-link key
        else m.group(0), text)
