"""Sign in to YouTube with Google, once per channel, to read that channel's
live YouTube Analytics (read-only).

How it works: you create a free "Desktop app" OAuth client in Google Cloud
(the setup steps are on Research > Insights), paste its client id and secret
here, then press Connect for a channel. Google asks you to sign in and allow
read-only access; this app never sees your Google password. What it keeps on
this computer, in data/, is the client id/secret and one refresh token per
channel (like the YouTube API key file). Disconnect revokes the token at Google
and deletes it here.

Scopes asked for: youtube.readonly and yt-analytics.readonly. Nothing can be
changed on your channel with them.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
SCOPES = ("https://www.googleapis.com/auth/youtube.readonly "
          "https://www.googleapis.com/auth/yt-analytics.readonly")
CLIENT_FILE = "google_oauth.json"
TOKEN_FILE = "google_tokens.json"
PENDING_SECONDS = 600


class AuthError(RuntimeError):
    """A readable failure. Never contains a secret or token."""


# ---- plumbing (replaceable in tests) -----------------------------------------

def _default_http(method: str, url: str, data: dict | None = None,
                  headers: dict | None = None) -> dict:
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method=method, headers={
        "User-Agent": "WhisperRadar", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            raw = r.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        try:
            err = json.loads(exc.read().decode("utf-8"))
            msg = (err.get("error_description")
                   or (err.get("error") or {}).get("message")
                   if isinstance(err.get("error"), dict) else
                   err.get("error_description") or err.get("error"))
        except Exception:  # noqa: BLE001
            msg = None
        raise AuthError(f"Google said: {msg or 'HTTP %d' % exc.code}") from None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise AuthError(f"Google is unreachable: {type(exc).__name__}") \
            from None


http = _default_http          # tests replace this: http(method, url, data, headers)


def _path(cfg, name: str) -> Path:
    return Path(cfg.db_path).parent / name


def _read(cfg, name: str) -> dict:
    try:
        data = json.loads(_path(cfg, name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(cfg, name: str, data: dict) -> None:
    p = _path(cfg, name)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    tmp.replace(p)


# ---- the OAuth client (id + secret) ------------------------------------------

def client(cfg) -> dict:
    c = _read(cfg, CLIENT_FILE)
    return {"client_id": (c.get("client_id") or "").strip(),
            "client_secret": (c.get("client_secret") or "").strip()}


def client_ready(cfg) -> bool:
    c = client(cfg)
    return bool(c["client_id"] and c["client_secret"])


def save_client(cfg, client_id: str, client_secret: str) -> None:
    """An empty secret keeps the saved one (so the form never shows it)."""
    client_id = (client_id or "").strip()
    secret = (client_secret or "").strip() or client(cfg)["client_secret"]
    if not client_id.endswith(".apps.googleusercontent.com"):
        raise AuthError("That does not look like a Google OAuth client id "
                        "(it ends with .apps.googleusercontent.com).")
    if not secret:
        raise AuthError("Paste the client secret too.")
    _write(cfg, CLIENT_FILE, {"client_id": client_id,
                              "client_secret": secret})


# ---- the sign-in flow (code + PKCE) -------------------------------------------

_pending: dict[str, dict] = {}


def begin(cfg, own_id, redirect_uri: str, back: str = "") -> str:
    """The Google sign-in address for one channel."""
    if not client_ready(cfg):
        raise AuthError("Save the OAuth client id and secret first.")
    now = time.time()
    for k in [k for k, v in _pending.items() if now - v["at"] > PENDING_SECONDS]:
        _pending.pop(k, None)
    state = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    _pending[state] = {"own": str(own_id), "verifier": verifier,
                       "redirect": redirect_uri, "at": now,
                       "back": back}
    q = {"client_id": client(cfg)["client_id"], "redirect_uri": redirect_uri,
         "response_type": "code", "scope": SCOPES, "state": state,
         "access_type": "offline", "prompt": "consent select_account",
         "code_challenge": challenge, "code_challenge_method": "S256"}
    return AUTH_URL + "?" + urllib.parse.urlencode(q)


def finish(cfg, state: str, code: str) -> tuple[str, dict]:
    """Trade the code for tokens, remember the refresh token for the channel
    that started the sign-in and look up which YouTube channel it is.
    Returns (own_id, {channel_id, title})."""
    pend = _pending.pop(state or "", None)
    if not pend or time.time() - pend["at"] > PENDING_SECONDS:
        raise AuthError("That sign-in link expired or was not started here. "
                        "Press Connect again.")
    c = client(cfg)
    tok = http("POST", TOKEN_URL, {
        "client_id": c["client_id"], "client_secret": c["client_secret"],
        "code": code, "code_verifier": pend["verifier"],
        "redirect_uri": pend["redirect"], "grant_type": "authorization_code"})
    refresh = tok.get("refresh_token")
    if not refresh:
        raise AuthError("Google did not return a refresh token. Remove this "
                        "app at myaccount.google.com/permissions and connect "
                        "again.")
    info = _channel_info(tok.get("access_token", ""))
    tokens = _read(cfg, TOKEN_FILE)
    tokens[pend["own"]] = {"refresh_token": refresh,
                           "channel_id": info.get("channel_id", ""),
                           "title": info.get("title", ""),
                           "at": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                               time.gmtime())}
    _write(cfg, TOKEN_FILE, tokens)
    _access.pop(pend["own"], None)
    info = {**info, "back": pend.get("back", "")}
    return pend["own"], info


def _channel_info(access_token: str) -> dict:
    data = http("GET", "https://www.googleapis.com/youtube/v3/channels?"
                "part=snippet&mine=true", None,
                {"Authorization": "Bearer " + access_token})
    items = data.get("items") or []
    if not items:
        raise AuthError("That Google account has no YouTube channel.")
    return {"channel_id": items[0].get("id", ""),
            "title": (items[0].get("snippet") or {}).get("title", "")}


# ---- tokens ------------------------------------------------------------------

_access: dict[str, tuple[str, float]] = {}


def connection(cfg, own_id) -> dict | None:
    """{channel_id, title, at} for a connected channel; never the token."""
    t = _read(cfg, TOKEN_FILE).get(str(own_id))
    if not t or not t.get("refresh_token"):
        return None
    return {"channel_id": t.get("channel_id", ""), "title": t.get("title", ""),
            "at": t.get("at", "")}


def access_token(cfg, own_id) -> str:
    key = str(own_id)
    cached = _access.get(key)
    if cached and cached[1] > time.time() + 60:
        return cached[0]
    t = _read(cfg, TOKEN_FILE).get(key)
    if not t or not t.get("refresh_token"):
        raise AuthError("This channel is not connected to Google yet.")
    c = client(cfg)
    try:
        tok = http("POST", TOKEN_URL, {
            "client_id": c["client_id"], "client_secret": c["client_secret"],
            "refresh_token": t["refresh_token"], "grant_type": "refresh_token"})
    except AuthError as exc:
        raise AuthError(f"{exc}. If the Google sign-in expired (apps in "
                        "Testing mode expire after 7 days), press Connect "
                        "again.") from None
    token = tok.get("access_token")
    if not token:
        raise AuthError("Google did not return an access token.")
    _access[key] = (token, time.time() + int(tok.get("expires_in") or 3000))
    return token


def disconnect(cfg, own_id) -> None:
    tokens = _read(cfg, TOKEN_FILE)
    t = tokens.pop(str(own_id), None)
    _access.pop(str(own_id), None)
    _write(cfg, TOKEN_FILE, tokens)
    if t and t.get("refresh_token"):
        try:
            http("POST", REVOKE_URL, {"token": t["refresh_token"]})
        except AuthError:
            pass          # it is gone from this computer either way
