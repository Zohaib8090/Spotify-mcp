"""
Hosted Spotify MCP server (for Render / any HTTPS host).

Claude, ChatGPT, Gemini, and Grok connect to https://<your-service>/mcp as custom connectors.
This server acts as its own OAuth authorization server, delegates login to Spotify, and
stores encrypted per-user refresh tokens in Firestore.

Required env:  SECRET_KEY, Firestore credentials
Optional env:  FIRESTORE_PROJECT_ID, SPOTIFY_CLIENT_ID, PUBLIC_URL, ALLOWED_SPOTIFY_USER_IDS,
              ALLOWED_REDIRECTS, PORT
"""
import base64
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.parse

import httpx
from cryptography.fernet import Fernet, InvalidToken
from google.api_core.exceptions import GoogleAPICallError
from google.auth.exceptions import GoogleAuthError
from pydantic import AnyHttpUrl, AnyUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import (
    AccessToken, AuthorizationCode, AuthorizationParams, AuthorizeError, RefreshToken, TokenError,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.fastmcp import FastMCP
from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull, OAuthToken
from mcp.server.transport_security import TransportSecuritySettings

import tools

log = logging.getLogger("spotify-mcp")
logging.basicConfig(level=logging.INFO)

# ------------------------------------------------------------------ config
SPOTIFY_CLIENT_ID = os.environ.get("SPOTIFY_CLIENT_ID", "")
PUBLIC_URL = (os.environ.get("PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL")
              or "http://localhost:10000").rstrip("/")
FIRESTORE_PROJECT_ID = os.environ.get("FIRESTORE_PROJECT_ID") or os.environ.get("GOOGLE_CLOUD_PROJECT", "")
FIRESTORE_CREDENTIALS_JSON = os.environ.get("FIRESTORE_CREDENTIALS_JSON", "")
FIRESTORE_CONFIGURED = bool(
    FIRESTORE_CREDENTIALS_JSON or os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    or (FIRESTORE_PROJECT_ID and (
        os.environ.get("FIRESTORE_USE_ADC", "").lower() == "true" or os.environ.get("K_SERVICE")
    ))
)
_secret = os.environ.get("SECRET_KEY", "")
SECRET_KEY_CONFIGURED = bool(_secret)
if not _secret:
    _secret = secrets.token_urlsafe(32)
    log.warning("SECRET_KEY not set: using a random one. Logins will break on every restart.")
FERNET = Fernet(base64.urlsafe_b64encode(hashlib.sha256(_secret.encode()).digest()))

ALLOWED_USERS = {u.strip() for u in os.environ.get("ALLOWED_SPOTIFY_USER_IDS", "").split(",") if u.strip()}
ALLOWED_REDIRECTS = {u.strip() for u in os.environ.get(
    "ALLOWED_REDIRECTS",
    "https://chatgpt.com/connector/oauth/i2SnEx4F2jQq,"
    "https://claude.ai/api/mcp/auth_callback,"
    "https://claude.com/api/mcp/auth_callback,"
    "https://chatgpt.com/api/mcp/auth_callback,"
    "https://chat.openai.com/api/mcp/auth_callback,"
    "https://grok.com/api/mcp/auth_callback,"
    "https://grok.com/connectors-oauth-exchange-code/,"
    "https://x.ai/api/mcp/auth_callback",
).split(",") if u.strip()}
LOOPBACK = re.compile(r"^http://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?(/|$)")
GEMINI_REDIRECT = re.compile(
    r"^https://oauth-redirect\.googleusercontent\.com/r/user_bound_custom-mcp-[a-f0-9]{24}$"
)

ACCOUNTS = "https://accounts.spotify.com"
SPOTIFY_SCOPES = " ".join([
    "user-read-private", "user-read-email",
    "user-read-playback-state", "user-modify-playback-state", "user-read-currently-playing",
    "user-read-recently-played", "user-top-read",
    "user-library-read", "user-library-modify",
    "playlist-read-private", "playlist-read-collaborative",
    "playlist-modify-public", "playlist-modify-private",
    "user-follow-read", "user-follow-modify",
    "ugc-image-upload",
])
ACCESS_TTL = 3600
REFRESH_TTL = 60 * 24 * 3600
CODE_TTL = 300
STATE_TTL = 600
SCOPE = "spotify"


def seal(data: dict) -> str:
    return FERNET.encrypt(json.dumps(data, separators=(",", ":")).encode()).decode()


def unseal(token: str, ttl: int | None = None) -> dict | None:
    try:
        return json.loads(FERNET.decrypt(token.encode(), ttl=ttl))
    except (InvalidToken, ValueError, TypeError):
        return None


def b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def callback_url() -> str:
    return f"{PUBLIC_URL}/spotify/callback"


COOKIE_NAME = "spotify_mcp_session"


class FirestoreSessionStore:
    """Persist encrypted Spotify refresh tokens under an opaque per-user session key."""

    def __init__(self):
        self._client = None
        self._lock = threading.Lock()

    @staticmethod
    def session_id(user_id: str, spotify_client_id: str, mcp_client_id: str) -> str:
        identity = "\0".join((user_id, spotify_client_id, mcp_client_id)).encode()
        return hmac.new(_secret.encode(), identity, hashlib.sha256).hexdigest()

    def _sessions(self):
        if not SECRET_KEY_CONFIGURED:
            raise RuntimeError("Set a stable SECRET_KEY before creating persistent Spotify sessions.")
        if not FIRESTORE_CONFIGURED:
            raise RuntimeError(
                "Persistent sessions are not configured. Set FIRESTORE_PROJECT_ID and "
                "FIRESTORE_CREDENTIALS_JSON (or provide Google Application Default Credentials)."
            )
        with self._lock:
            if self._client is None:
                from google.cloud import firestore
                from google.oauth2 import service_account

                credentials = None
                if FIRESTORE_CREDENTIALS_JSON:
                    info = json.loads(FIRESTORE_CREDENTIALS_JSON)
                    credentials = service_account.Credentials.from_service_account_info(info)
                self._client = firestore.Client(project=FIRESTORE_PROJECT_ID or None, credentials=credentials)
        return self._client.collection("spotify_mcp_sessions")

    def check(self) -> None:
        self._sessions().document("_service_status").get()

    def put_refresh_token(
        self, user_id: str, spotify_client_id: str, mcp_client_id: str, refresh_token: str,
    ) -> None:
        session_id = self.session_id(user_id, spotify_client_id, mcp_client_id)
        self._sessions().document(session_id).set({
            "refresh_token": seal({"rt": refresh_token}),
            "spotify_client_id": spotify_client_id,
            "updated_at": time.time(),
        })

    def get_refresh_token(self, user_id: str, spotify_client_id: str, mcp_client_id: str) -> str | None:
        session_id = self.session_id(user_id, spotify_client_id, mcp_client_id)
        snapshot = self._sessions().document(session_id).get()
        if not snapshot.exists:
            return None
        data = snapshot.to_dict() or {}
        if data.get("spotify_client_id") != spotify_client_id:
            return None
        token = unseal(data.get("refresh_token", ""))
        return token.get("rt") if token else None

    def delete_session(self, user_id: str, spotify_client_id: str, mcp_client_id: str) -> None:
        session_id = self.session_id(user_id, spotify_client_id, mcp_client_id)
        self._sessions().document(session_id).delete()


session_store = FirestoreSessionStore()


async def session_storage_status() -> str:
    if not SECRET_KEY_CONFIGURED:
        return "secret_key_missing"
    if not FIRESTORE_CONFIGURED:
        return "not_configured"
    try:
        await run_in_threadpool(session_store.check)
    except (GoogleAPICallError, GoogleAuthError, RuntimeError, ValueError) as exc:
        log.error("Firestore health check failed: %s", type(exc).__name__)
        return "unavailable"
    return "available"


async def ensure_session(data: dict) -> bool:
    """Migrate older self-contained tokens, then verify the matching user session exists."""
    user_id = data.get("sub")
    spotify_client_id = data.get("scid") or SPOTIFY_CLIENT_ID
    mcp_client_id = data.get("c")
    if not user_id or not spotify_client_id or not mcp_client_id:
        return False
    if data.get("rt"):
        await run_in_threadpool(
            session_store.put_refresh_token, user_id, spotify_client_id, mcp_client_id, data["rt"],
        )
    return await run_in_threadpool(
        session_store.get_refresh_token, user_id, spotify_client_id, mcp_client_id,
    ) is not None


def browser_session(request: Request) -> dict | None:
    data = unseal(request.cookies.get(COOKIE_NAME, ""))
    if not data or data.get("exp", 0) < time.time():
        return None
    if not all(data.get(key) for key in ("sub", "scid", "c", "csrf")):
        return None
    return data


# ------------------------------------------------------------------ OAuth client model
class OpenClient(OAuthClientInformationFull):
    """Any dynamically registered client is accepted, but only with approved redirect URIs."""

    def validate_redirect_uri(self, redirect_uri):
        if redirect_uri is None:
            raise InvalidRedirectUriError("redirect_uri is required")
        u = str(redirect_uri)
        if u in ALLOWED_REDIRECTS or LOOPBACK.match(u) or GEMINI_REDIRECT.match(u):
            return redirect_uri
        raise InvalidRedirectUriError(f"Redirect URI '{u}' is not allowed")

    def validate_scope(self, requested_scope):
        return [SCOPE]


def _client(client_id: str) -> OpenClient:
    return OpenClient(
        client_id=client_id, redirect_uris=[AnyUrl("https://claude.ai/api/mcp/auth_callback")],
        token_endpoint_auth_method="none", grant_types=["authorization_code", "refresh_token"],
        response_types=["code"], scope=SCOPE,
    )


# ------------------------------------------------------------------ OAuth provider
class SpotifyBackedProvider:
    async def get_client(self, client_id: str):
        return _client(client_id)

    async def register_client(self, client_info) -> None:
        return None  # stateless: every client is accepted by get_client

    async def authorize(self, client, params: AuthorizationParams) -> str:
        verifier = secrets.token_urlsafe(64)
        state = seal({
            "c": client.client_id, "ru": str(params.redirect_uri),
            "ex": params.redirect_uri_provided_explicitly, "cc": params.code_challenge,
            "s": params.state, "res": params.resource, "v": verifier,
        })
        return f"{PUBLIC_URL}/spotify/setup?state={urllib.parse.quote(state)}"

    async def load_authorization_code(self, client, authorization_code: str):
        d = unseal(authorization_code, ttl=CODE_TTL)
        if not d or d.get("t") != "code" or d.get("c") != client.client_id:
            return None
        return AuthorizationCode(
            code=authorization_code, scopes=[SCOPE], expires_at=time.time() + CODE_TTL,
            client_id=client.client_id, code_challenge=d["cc"], redirect_uri=AnyUrl(d["ru"]),
            redirect_uri_provided_explicitly=d["ex"], resource=d.get("res"), subject=d.get("sub"),
        )

    def _issue(
        self, client_id: str, user_id: str, spotify_client_id: str, resource: str | None,
    ) -> OAuthToken:
        now = int(time.time())
        access = seal({"t": "a", "sub": user_id, "c": client_id, "scid": spotify_client_id,
                       "res": resource, "exp": now + ACCESS_TTL})
        refresh = seal({"t": "r", "sub": user_id, "c": client_id, "scid": spotify_client_id,
                        "res": resource, "exp": now + REFRESH_TTL})
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=ACCESS_TTL,
                          scope=SCOPE, refresh_token=refresh)

    async def exchange_authorization_code(self, client, authorization_code: AuthorizationCode) -> OAuthToken:
        d = unseal(authorization_code.code, ttl=CODE_TTL)
        if not d:
            raise TokenError(error="invalid_grant", error_description="authorization code expired")
        if not await ensure_session(d):
            raise TokenError(error="invalid_grant", error_description="Spotify connection is missing. Reconnect.")
        return self._issue(client.client_id, d["sub"], d.get("scid") or SPOTIFY_CLIENT_ID, d.get("res"))

    async def load_refresh_token(self, client, refresh_token: str):
        d = unseal(refresh_token)
        if not d or d.get("t") != "r" or d.get("c") != client.client_id or d.get("exp", 0) < time.time():
            return None
        if not await ensure_session(d):
            return None
        return RefreshToken(token=refresh_token, client_id=client.client_id, scopes=[SCOPE],
                            expires_at=d["exp"], resource=d.get("res"), subject=d.get("sub"))

    async def exchange_refresh_token(self, client, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        d = unseal(refresh_token.token)
        if not d or not await ensure_session(d):
            raise TokenError(error="invalid_grant", error_description="invalid refresh token")
        return self._issue(client.client_id, d["sub"], d.get("scid") or SPOTIFY_CLIENT_ID, d.get("res"))

    async def load_access_token(self, token: str):
        d = unseal(token)
        if not d or d.get("t") != "a" or d.get("exp", 0) < time.time():
            return None
        if not await ensure_session(d):
            return None
        return AccessToken(token=token, client_id=d["c"], scopes=[SCOPE], expires_at=d["exp"],
                           resource=d.get("res"), subject=d.get("sub"))

    async def revoke_token(self, token) -> None:
        d = unseal(token.token if hasattr(token, "token") else token)
        if d and d.get("sub") and d.get("scid") and d.get("c"):
            await run_in_threadpool(
                session_store.delete_session, d["sub"], d["scid"], d["c"],
            )
            cache_key = session_store.session_id(d["sub"], d["scid"], d["c"])
            with _spotify_cache_lock:
                _spotify_cache.pop(cache_key, None)


provider = SpotifyBackedProvider()

# ------------------------------------------------------------------ MCP server
mcp = FastMCP(
    "spotify",
    auth_server_provider=provider,
    auth=AuthSettings(
        issuer_url=AnyHttpUrl(PUBLIC_URL or "http://localhost:10000"),
        resource_server_url=AnyHttpUrl((PUBLIC_URL or "http://localhost:10000") + "/mcp"),
        client_registration_options=ClientRegistrationOptions(
            enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]),
        revocation_options=RevocationOptions(enabled=True),
        required_scopes=[],
        validate_token_resource=False,
    ),
    host="0.0.0.0",
    port=int(os.environ.get("PORT", "10000")),
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)

_spotify_cache: dict[str, tuple[str, float]] = {}
_spotify_cache_lock = threading.Lock()


def spotify_token() -> str:
    at = get_access_token()
    if at is None:
        raise RuntimeError("Not authenticated")
    d = unseal(at.token)
    if not d:
        raise RuntimeError("Invalid token")
    user_id = d.get("sub")
    spotify_client_id = d.get("scid") or SPOTIFY_CLIENT_ID
    mcp_client_id = d.get("c")
    if not user_id or not spotify_client_id or not mcp_client_id:
        raise RuntimeError("Spotify connection is incomplete. Reconnect and enter your Spotify Client ID.")
    key = session_store.session_id(user_id, spotify_client_id, mcp_client_id)
    with _spotify_cache_lock:
        cached = _spotify_cache.get(key)
        if cached and cached[1] > time.time():
            return cached[0]
        refresh_token = session_store.get_refresh_token(user_id, spotify_client_id, mcp_client_id)
        if not refresh_token:
            raise RuntimeError("Spotify connection not found. Reconnect from your MCP client.")
        r = httpx.post(f"{ACCOUNTS}/api/token", data={
            "grant_type": "refresh_token", "refresh_token": refresh_token,
            "client_id": spotify_client_id}, timeout=20)
        if r.status_code != 200:
            raise RuntimeError(f"Spotify refresh failed ({r.status_code}). Reconnect the connector.")
        new = r.json()
        if new.get("refresh_token") and new["refresh_token"] != refresh_token:
            session_store.put_refresh_token(
                user_id, spotify_client_id, mcp_client_id, new["refresh_token"],
            )
        _spotify_cache[key] = (new["access_token"], time.time() + new.get("expires_in", 3600) - 60)
        return new["access_token"]


tools.register(mcp, spotify_token)


def _page(title: str, content: str) -> str:
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)} - Spotify MCP</title>
<style>
:root{{color-scheme:dark;--bg:#101510;--panel:#1b211c;--text:#f4f7f4;--muted:#b5c0b7;--green:#1ed760;--line:#344138}}
*{{box-sizing:border-box}}body{{margin:0;background:radial-gradient(ellipse at 50% 0,#223126,var(--bg) 60%);color:var(--text);font:16px/1.55 system-ui,sans-serif}}
main{{max-width:820px;margin:48px auto;padding:0 20px}}.brand{{color:var(--green);font-weight:700;letter-spacing:.04em}}
section{{background:var(--panel);border:1px solid var(--line);border-radius:18px;padding:24px;margin:18px 0}}
h1{{font-size:clamp(2rem,6vw,3rem);line-height:1.1;margin:.3em 0}}h2{{font-size:1.15rem;margin:0 0 8px}}
p,li{{color:var(--muted)}}a{{color:var(--green)}}code{{overflow-wrap:anywhere;background:#101510;padding:3px 7px;border-radius:5px}}
.status{{display:inline-flex;align-items:center;gap:8px;color:#c5f7d4}}.status-warning{{color:#ffd69a}}.dot{{width:9px;height:9px;border-radius:50%;background:var(--green)}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:14px}}.grid section{{margin:0}}
label{{display:block;font-weight:650;margin:20px 0 7px}}input{{width:100%;padding:13px;border:1px solid #536257;border-radius:9px;background:#101510;color:var(--text);font:inherit}}
button{{margin-top:16px;padding:12px 18px;border:0;border-radius:99px;background:var(--green);color:#08200f;font:inherit;font-weight:700;cursor:pointer}}
.small{{font-size:.9rem}}footer{{color:var(--muted);font-size:.85rem;padding:10px 0 30px}}
</style></head><body><main>{content}</main></body></html>"""


def _error_page(title: str, message: str, detail: str = "", status_code: int = 400) -> HTMLResponse:
    content = (f'<p class="brand">SPOTIFY MCP</p><section><h1>{html.escape(title)}</h1>'
               f'<p>{html.escape(message)}</p>')
    if detail:
        content += f'<p class="small">{html.escape(detail)}</p>'
    content += '<p><a href="/">Return to service status</a></p></section>'
    return HTMLResponse(_page(title, content), status_code=status_code, headers={
        "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
    })


def _spotify_authorize_url(spotify_client_id: str, state: str) -> str:
    verifier_state = unseal(state, ttl=STATE_TTL)
    if not verifier_state:
        raise ValueError("The connection request expired. Start connecting from your MCP client again.")
    verifier_state["scid"] = spotify_client_id
    signed_state = seal(verifier_state)
    challenge = b64url(hashlib.sha256(verifier_state["v"].encode()).digest())
    return f"{ACCOUNTS}/authorize?" + urllib.parse.urlencode({
        "client_id": spotify_client_id, "response_type": "code",
        "redirect_uri": callback_url(), "scope": SPOTIFY_SCOPES, "state": signed_state,
        "code_challenge_method": "S256", "code_challenge": challenge,
    })


def _back(st: dict, **params) -> RedirectResponse:
    if st.get("s") is not None:
        params["state"] = st["s"]
    sep = "&" if "?" in st["ru"] else "?"
    return RedirectResponse(st["ru"] + sep + urllib.parse.urlencode(params), status_code=302)


@mcp.custom_route("/spotify/callback", methods=["GET"])
async def spotify_callback(request: Request):
    q = request.query_params
    st = unseal(q.get("state", ""), ttl=STATE_TTL)
    if not st or not st.get("scid"):
        return _error_page("Connection expired", "This Spotify login request is invalid or expired.",
                           "Start connecting from your MCP client again.")
    if "error" in q or "code" not in q:
        return _back(st, error="access_denied", error_description=q.get("error", "cancelled"))
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(f"{ACCOUNTS}/api/token", data={
            "grant_type": "authorization_code", "code": q["code"], "redirect_uri": callback_url(),
            "client_id": st["scid"], "code_verifier": st["v"]})
        if r.status_code != 200:
            log.warning("Spotify token exchange failed: %s %s", r.status_code, r.text[:200])
            return _back(st, error="server_error", error_description="Spotify token exchange failed")
        tok = r.json()
        me = await c.get("https://api.spotify.com/v1/me",
                         headers={"Authorization": f"Bearer {tok['access_token']}"})
    uid = me.json().get("id") if me.status_code == 200 else None
    if not uid:
        return _back(st, error="server_error", error_description="Spotify could not confirm the account. Try again.")
    if ALLOWED_USERS and uid not in ALLOWED_USERS:
        log.warning("Rejected Spotify user %s", uid)
        return _back(st, error="access_denied", error_description="This Spotify account is not allowed")
    if "refresh_token" not in tok:
        return _back(st, error="server_error", error_description="Spotify returned no refresh token")
    try:
        await run_in_threadpool(
            session_store.put_refresh_token, uid, st["scid"], st["c"], tok["refresh_token"],
        )
    except (GoogleAPICallError, GoogleAuthError, RuntimeError, ValueError):
        log.exception("Could not save Spotify session in Firestore")
        return _back(st, error="server_error",
                     error_description="Could not save your connection. Check Firestore setup and try again.")
    code = seal({"t": "code", "c": st["c"], "ru": st["ru"], "ex": st["ex"], "cc": st["cc"],
                 "scid": st["scid"], "res": st.get("res"), "sub": uid})
    response = _back(st, code=code)
    response.set_cookie(
        COOKIE_NAME,
        seal({"sub": uid, "scid": st["scid"], "c": st["c"], "csrf": secrets.token_urlsafe(24),
              "exp": int(time.time()) + REFRESH_TTL}),
        max_age=REFRESH_TTL, httponly=True, secure=PUBLIC_URL.startswith("https://"),
        samesite="lax", path="/",
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@mcp.custom_route("/spotify/setup", methods=["GET", "POST"])
async def spotify_setup(request: Request):
    state = request.query_params.get("state", "")
    state_data = unseal(state, ttl=STATE_TTL)
    if not state_data or not state_data.get("c") or not state_data.get("ru"):
        return _error_page("Connection expired", "This Spotify login request is invalid or expired.",
                           "Start connecting from your MCP client again.")
    if not SECRET_KEY_CONFIGURED:
        return _error_page(
            "Encryption key is not configured",
            "This service cannot safely save Spotify connections yet.",
            "The service owner must set a stable SECRET_KEY before users can connect.",
            status_code=503,
        )
    if not FIRESTORE_CONFIGURED:
        return _error_page(
            "Persistent storage is not configured",
            "This service cannot save Spotify connections yet.",
            "The service owner must configure Firestore before users can connect.",
            status_code=503,
        )
    storage_state = await session_storage_status()
    if storage_state != "available":
        return _error_page(
            "Persistent storage is unavailable",
            "This service cannot save Spotify connections right now.",
            f"Current storage status: {storage_state}. Try again later or contact the service owner.",
            status_code=503,
        )

    client_id = ""
    if request.method == "POST":
        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/x-www-form-urlencoded":
            return _error_page("Invalid setup request", "Submit the Spotify Client ID using the setup form.")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 4096:
                return _error_page("Invalid setup request", "The setup form is too large.")
            body.extend(chunk)
        form = urllib.parse.parse_qs(body.decode("utf-8", errors="replace"))
        client_id = form.get("client_id", [""])[0].strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", client_id):
            return _error_page("Invalid Spotify Client ID", "Enter a valid Spotify app Client ID.",
                               "Find it in your Spotify Developer Dashboard; never enter a client secret.")
        return RedirectResponse(_spotify_authorize_url(client_id, state), status_code=302)

    escaped_state = html.escape(state, quote=True)
    escaped_client_id = html.escape(client_id, quote=True)
    callback = html.escape(callback_url())
    content = f"""<p class="brand">SPOTIFY MCP</p><section>
<h1>Connect Spotify</h1><p>Enter the Client ID for the Spotify app you want to use.
Your Spotify login and permissions stay with your Spotify account.</p>
<form method="post" action="/spotify/setup?state={escaped_state}">
<label for="client_id">Spotify app Client ID</label>
<input id="client_id" name="client_id" value="{escaped_client_id}" autocomplete="off" required
       maxlength="128" pattern="[A-Za-z0-9_-]+">
<p class="small">Register this exact redirect URI in your Spotify app:
<br><code>{callback}</code></p>
<p class="small">Use a Client ID only. This server uses PKCE and will never ask for your Spotify client secret.</p>
<button type="submit">Continue to Spotify</button></form></section>"""
    return HTMLResponse(_page("Connect Spotify", content), headers={
        "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
    })


@mcp.custom_route("/", methods=["GET"])
async def root(request: Request):
    endpoint = html.escape(f"{PUBLIC_URL}/mcp")
    callback = html.escape(callback_url())
    client_mode = "Enter your own Spotify app Client ID when connecting."
    storage_state = await session_storage_status()
    browser = browser_session(request)
    connected = bool(browser and storage_state == "available" and await ensure_session(browser))
    csrf = html.escape(browser["csrf"], quote=True) if connected and browser else ""
    if connected and browser:
        connection_status = f"""<p class="status"><span class="dot"></span>Connected to Spotify</p>
<form action="/spotify/disconnect" method="post">
<input type="hidden" name="csrf" value="{csrf}">
<button type="submit">Disconnect / log out</button></form>
<p class="small">Disconnecting deletes this browser's saved Spotify connection and invalidates its MCP tokens.</p>"""
    elif browser and storage_state != "available":
        connection_status = '<p class="status status-warning">Connection status unavailable.</p><p class="small">Firestore is not reachable, so this dashboard cannot verify or disconnect the saved session right now.</p>'
    else:
        connection_status = '<p class="status">Disconnected</p><p class="small">Connect from your MCP client to create a saved session.</p>'
    storage_status = {
        "available": "Firestore session storage is available",
        "unavailable": "Firestore session storage is unavailable",
        "not_configured": "Firestore session storage is not configured",
        "secret_key_missing": "Stable token encryption key is not configured",
    }[storage_state]
    service_status = (
        '<p class="status"><span class="dot"></span>Service is running</p>'
        if storage_state == "available" else
        f'<p class="status status-warning">Service setup required: {html.escape(storage_status)}.</p>'
    )
    content = f"""<p class="brand">SPOTIFY MCP</p><h1>Your music, connected.</h1>
<p>Control Spotify from an MCP-compatible AI client. Sign in directly with Spotify and choose
which Spotify app Client ID to use.</p>{service_status}
<div class="grid"><section><h2>MCP endpoint</h2><p><code>{endpoint}</code></p>
<p class="small">Add this URL as a remote MCP server in your AI client.</p></section>
<section><h2>Your Spotify app</h2><p>{html.escape(client_mode)}</p>
<p class="small">PKCE is used; a Spotify client secret is not needed or requested.</p></section></div>
<section><h2>Your connection</h2>{connection_status}</section>
<section><h2>Setup checklist</h2><ol>
<li>Create a Spotify app in the <a href="https://developer.spotify.com/dashboard">Spotify Developer Dashboard</a>.</li>
<li>Add this redirect URI to the app: <code>{callback}</code></li>
<li>In your MCP client, connect to <code>{endpoint}</code> and enter your Spotify Client ID.</li>
<li>If your Spotify app is in Development mode, add your Spotify account as an allowed user.</li>
</ol></section>
<section><h2>Service status</h2><p>Health check: <a href="/healthz">/healthz</a> -
Machine-readable status: <a href="/api/status">/api/status</a></p>
<p>Account access: <strong>{"restricted by an account allowlist" if ALLOWED_USERS else "public"}</strong></p>
<p class="small">{html.escape(storage_status)}. Per-user Spotify refresh tokens are encrypted before storage.</p>
<p class="small">This integration uses the Spotify Web API. Spotify Premium is generally required for playback control; search and other features depend on Spotify account access and current API rules.</p>
<p class="small">Free hosting plans may sleep while idle. Use an always-on plan for continuous availability.</p></section>
<footer>Spotify MCP - Your Spotify access is authorized by Spotify.</footer>"""
    response = HTMLResponse(_page("Spotify MCP", content), headers={"Cache-Control": "no-store"})
    if browser and storage_state == "available" and not connected:
        response.delete_cookie(COOKIE_NAME, path="/", secure=PUBLIC_URL.startswith("https://"),
                               httponly=True, samesite="lax")
    return response


@mcp.custom_route("/spotify/disconnect", methods=["POST"])
async def spotify_disconnect(request: Request):
    browser = browser_session(request)
    if not browser:
        response = RedirectResponse("/", status_code=303)
        response.delete_cookie(COOKIE_NAME, path="/", secure=PUBLIC_URL.startswith("https://"),
                               httponly=True, samesite="lax")
        return response

    origin = request.headers.get("origin")
    if origin and origin.rstrip("/") != PUBLIC_URL:
        return _error_page("Request rejected", "The disconnect request did not come from this service.",
                           status_code=403)
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/x-www-form-urlencoded":
        return _error_page("Invalid disconnect request", "Use the disconnect button on this page.",
                           status_code=400)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 4096:
            return _error_page("Invalid disconnect request", "The disconnect form is too large.")
        body.extend(chunk)
    form = urllib.parse.parse_qs(body.decode("utf-8", errors="replace"))
    csrf = form.get("csrf", [""])[0]
    if not hmac.compare_digest(csrf, browser["csrf"]):
        return _error_page("Request rejected", "The disconnect form expired. Reload the page and try again.",
                           status_code=403)

    await run_in_threadpool(
        session_store.delete_session, browser["sub"], browser["scid"], browser["c"],
    )
    cache_key = session_store.session_id(browser["sub"], browser["scid"], browser["c"])
    with _spotify_cache_lock:
        _spotify_cache.pop(cache_key, None)
    response = RedirectResponse("/", status_code=303)
    response.delete_cookie(COOKIE_NAME, path="/", secure=PUBLIC_URL.startswith("https://"),
                           httponly=True, samesite="lax")
    return response


@mcp.custom_route("/api/status", methods=["GET"])
async def service_status(request: Request):
    storage_state = await session_storage_status()
    browser = browser_session(request)
    connected = bool(browser and storage_state == "available" and await ensure_session(browser))
    connection_state = (
        "connected" if connected else
        "unknown" if browser and storage_state != "available" else
        "disconnected"
    )
    return JSONResponse({
        "service": "spotify-mcp",
        "status": "ok" if storage_state == "available" else "degraded",
        "mcp_endpoint": f"{PUBLIC_URL}/mcp",
        "spotify_callback": callback_url(),
        "client_id_mode": "shared_default_available" if SPOTIFY_CLIENT_ID else "bring_your_own",
        "access_mode": "restricted" if ALLOWED_USERS else "public",
        "session_storage": storage_state,
        "connection": connection_state,
        "health_check": "/healthz",
    }, headers={"Cache-Control": "no-store"})


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(request: Request):
    return PlainTextResponse("ok")


def check_config() -> None:
    if not SECRET_KEY_CONFIGURED:
        log.error("SECRET_KEY is missing; Spotify connection setup is disabled.")
    if not FIRESTORE_CONFIGURED:
        log.error("Firestore credentials are missing; Spotify connection setup is disabled.")
    if not PUBLIC_URL.startswith("https://") and "localhost" not in PUBLIC_URL:
        log.warning("PUBLIC_URL is not https; Claude requires HTTPS for remote connectors.")


KEEPALIVE_SECONDS = int(os.environ.get("KEEPALIVE_SECONDS", "600"))  # 0 disables; Render sleeps after 15 min idle


def keepalive_loop(url: str, interval: int, sleep=time.sleep, get=None) -> None:
    """Ping our own public URL so Render sees inbound traffic and keeps the free instance awake."""
    get = get or httpx.get
    while True:
        sleep(interval)
        try:
            r = get(url, timeout=30)
            log.info("keepalive %s -> %s", url, r.status_code)
        except Exception as e:  # never let the pinger die
            log.warning("keepalive failed: %s", e)


def start_keepalive() -> None:
    import threading
    if KEEPALIVE_SECONDS <= 0:
        log.info("Keep-alive disabled")
        return
    if not PUBLIC_URL.startswith("https://"):
        log.info("Keep-alive skipped (PUBLIC_URL is not a public https URL)")
        return
    threading.Thread(target=keepalive_loop, args=(f"{PUBLIC_URL}/healthz", KEEPALIVE_SECONDS),
                     daemon=True, name="keepalive").start()
    log.info("Keep-alive started: pinging %s/healthz every %ss", PUBLIC_URL, KEEPALIVE_SECONDS)


if __name__ == "__main__":
    check_config()
    start_keepalive()
    log.info("MCP endpoint: %s/mcp   Spotify redirect URI to register: %s", PUBLIC_URL, callback_url())
    mcp.run(transport="streamable-http")
