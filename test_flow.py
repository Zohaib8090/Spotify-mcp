"""End-to-end test of the hosted server with Spotify mocked out. Run: python test_flow.py"""
import asyncio, base64, hashlib, json, os, secrets, sys, urllib.parse

os.environ.update(SPOTIFY_CLIENT_ID="testclient", PUBLIC_URL="https://example.onrender.com",
                  SECRET_KEY="test-secret", ALLOWED_SPOTIFY_USER_IDS="zohaib",
                  FIRESTORE_PROJECT_ID="test-project", FIRESTORE_CREDENTIALS_JSON="{}")

import httpx
from starlette.testclient import TestClient

import app as A

CALLS = []
SPOTIFY_REFRESH_FORMS = []
SPOTIFY_CODE_FORMS = []


def fake_response(status, data, url="https://x"):
    return httpx.Response(status, json=data, request=httpx.Request("GET", url))


def spotify_sync(method, url, **kw):
    CALLS.append((method, url, kw.get("json"), kw.get("params"), kw.get("content")))
    if url.endswith("/me/playlists"):
        return fake_response(200, {"items": [{"name": "BEST FOR ME", "id": "PL1", "uri": "spotify:playlist:PL1",
                                              "owner": {"display_name": "Zohaib"}, "public": False}]})
    if "/playlists/PL1/items" in url:
        return fake_response(404, {"error": {"message": "not found"}})  # force the /tracks fallback
    if "/playlists/PL1/tracks" in url:
        items = [{"track": {"name": f"Song {i}", "uri": f"spotify:track:T{i}", "artists": [{"name": "A"}],
                            "album": {"name": "Alb"}, "external_urls": {"spotify": "u"}}} for i in range(12)]
        return fake_response(200, {"items": items, "next": None})
    if url.endswith("/me/player/play"):
        return httpx.Response(204, request=httpx.Request("PUT", url))
    return fake_response(200, {"id": "zohaib"})


def spotify_post(url, data=None, **kw):
    assert "accounts.spotify.com" in url
    SPOTIFY_REFRESH_FORMS.append(data)
    return fake_response(200, {
        "access_token": "SP_ACCESS", "refresh_token": "SP_REFRESH_ROTATED", "expires_in": 3600,
    })


class FakeAsync:
    def __init__(self, *a, **k): pass
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    async def post(self, url, data=None, **kw):
        SPOTIFY_CODE_FORMS.append(data)
        assert data["code_verifier"] and data["redirect_uri"].endswith("/spotify/callback"), data
        return fake_response(200, {"access_token": "SP_ACCESS", "refresh_token": "SP_REFRESH", "expires_in": 3600})
    async def get(self, url, headers=None, **kw):
        return fake_response(200, {"id": "zohaib"})


httpx.request = spotify_sync
httpx.post = spotify_post
httpx.AsyncClient = FakeAsync
A.httpx = httpx


def ok(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        sys.exit(1)


class MemorySessionStore:
    def __init__(self, records=None):
        self.records = records if records is not None else {}
        self.available = True

    @staticmethod
    def session_id(user_id, spotify_client_id, mcp_client_id):
        return A.FirestoreSessionStore.session_id(user_id, spotify_client_id, mcp_client_id)

    def put_refresh_token(self, user_id, spotify_client_id, mcp_client_id, refresh_token):
        key = self.session_id(user_id, spotify_client_id, mcp_client_id)
        self.records[key] = {
            "refresh_token": A.seal({"rt": refresh_token}),
            "spotify_client_id": spotify_client_id,
        }

    def get_refresh_token(self, user_id, spotify_client_id, mcp_client_id):
        record = self.records.get(self.session_id(user_id, spotify_client_id, mcp_client_id))
        if not record or record["spotify_client_id"] != spotify_client_id:
            return None
        return A.unseal(record["refresh_token"])["rt"]

    def delete_session(self, user_id, spotify_client_id, mcp_client_id):
        self.records.pop(self.session_id(user_id, spotify_client_id, mcp_client_id), None)

    def check(self):
        if not self.available:
            raise RuntimeError("Firestore is unavailable")
        return None


class FakeDocument:
    def __init__(self, documents, key):
        self.documents = documents
        self.key = key

    def set(self, value):
        self.documents[self.key] = value

    def get(self):
        return type("Snapshot", (), {
            "exists": self.key in self.documents,
            "to_dict": lambda snapshot: self.documents.get(self.key),
        })()

    def delete(self):
        self.documents.pop(self.key, None)


class FakeFirestoreClient:
    def __init__(self):
        self.documents = {}

    def collection(self, name):
        assert name == "spotify_mcp_sessions"
        return self

    def document(self, key):
        return FakeDocument(self.documents, key)


firestore_store = A.FirestoreSessionStore()
firestore_store._client = FakeFirestoreClient()
firestore_store.put_refresh_token("u1", "spotify-app", "mcp-client", "secret-refresh")
document = firestore_store._client.documents[
    firestore_store.session_id("u1", "spotify-app", "mcp-client")
]
ok(firestore_store.get_refresh_token("u1", "spotify-app", "mcp-client") == "secret-refresh" and
   "u1" not in document and document["refresh_token"] != "secret-refresh",
   "Firestore adapter encrypts refresh tokens and stores no raw Spotify account ID")
firestore_store.put_refresh_token("u2", "spotify-app", "mcp-client", "other-refresh")
ok(firestore_store.get_refresh_token("u2", "spotify-app", "mcp-client") == "other-refresh" and
   firestore_store.get_refresh_token("u1", "spotify-app", "mcp-client") == "secret-refresh",
   "Firestore adapter scopes separate account records")
firestore_store.delete_session("u1", "spotify-app", "mcp-client")
ok(firestore_store.get_refresh_token("u1", "spotify-app", "mcp-client") is None,
   "Firestore adapter deletes the requested account session")


A.session_store = MemorySessionStore()


REDIRECT = "https://claude.ai/api/mcp/auth_callback"
SUPPORTED_REDIRECTS = [
    REDIRECT,
    "https://claude.com/api/mcp/auth_callback",
    "https://chatgpt.com/api/mcp/auth_callback",
    "https://chat.openai.com/api/mcp/auth_callback",
    "https://grok.com/api/mcp/auth_callback",
    "https://grok.com/connectors-oauth-exchange-code/",
    "https://x.ai/api/mcp/auth_callback",
    "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-28c6d85fbc7f5ce26fb0b285",
]
verifier = secrets.token_urlsafe(64)
challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
H = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}

for redirect in SUPPORTED_REDIRECTS:
    client = A.OpenClient(client_id="s", redirect_uris=[A.AnyUrl(redirect)], token_endpoint_auth_method="none",
                          grant_types=["authorization_code", "refresh_token"], response_types=["code"], scope=A.SCOPE)
    ok(client.validate_redirect_uri(redirect) == redirect, f"{redirect} is accepted as a valid OAuth redirect")

with TestClient(A.mcp.streamable_http_app(), base_url="https://example.onrender.com", follow_redirects=False) as c:
    r = c.get("/")
    ok(r.status_code == 200 and "MCP endpoint" in r.text and "/spotify/callback" in r.text and
       "Spotify Premium" in r.text and "Spotify Web API" in r.text,
       "homepage displays setup, service information, and playback requirements")

    r = c.get("/api/status")
    ok(r.status_code == 200 and r.json()["status"] == "ok" and
       r.json()["client_id_mode"] == "shared_default_available" and "zohaib" not in r.text and
       r.json()["access_mode"] == "restricted" and "testclient" not in r.text,
       "status endpoint reports safe service diagnostics and access mode")
    ok(r.json()["session_storage"] == "available" and r.json()["connection"] == "disconnected",
       "status shows available durable storage and a disconnected browser session")
    saved_allowed_users = A.ALLOWED_USERS
    A.ALLOWED_USERS = set()
    r = c.get("/api/status")
    ok(r.json()["access_mode"] == "public", "unrestricted deployment reports public account access")
    A.ALLOWED_USERS = saved_allowed_users

    r = c.get("/.well-known/oauth-authorization-server")
    ok(r.status_code == 200 and "registration_endpoint" in r.json(), "OAuth metadata published")

    r = c.get("/.well-known/oauth-protected-resource/mcp")
    ok(r.status_code == 200, f"protected-resource metadata ({r.status_code})")

    r = c.post("/register", json={"redirect_uris": [REDIRECT], "token_endpoint_auth_method": "none",
                                  "client_name": "Claude", "grant_types": ["authorization_code", "refresh_token"],
                                  "response_types": ["code"]})
    ok(r.status_code in (200, 201), f"dynamic client registration ({r.status_code})")
    cid = r.json()["client_id"]

    bad = c.get("/authorize", params={"response_type": "code", "client_id": cid, "redirect_uri": "https://evil.com/cb",
                                      "code_challenge": challenge, "code_challenge_method": "S256", "state": "s"})
    ok(bad.status_code == 400 or "evil.com" not in bad.headers.get("location", ""), "evil redirect_uri rejected")

    r = c.get("/authorize", params={"response_type": "code", "client_id": cid, "redirect_uri": REDIRECT,
                                    "code_challenge": challenge, "code_challenge_method": "S256", "state": "xyz",
                                    "scope": "spotify"})
    loc = r.headers.get("location", "")
    setup_url = urllib.parse.urlparse(loc)
    setup_state = urllib.parse.parse_qs(setup_url.query)["state"][0]
    ok(r.status_code == 302 and setup_url.path == "/spotify/setup", "authorize opens the Spotify app setup step")
    A.FIRESTORE_CONFIGURED = False
    r = c.get("/spotify/setup", params={"state": setup_state})
    ok(r.status_code == 503 and "Firestore" in r.text,
       "connection setup explains that persistent storage must be configured")
    r = c.get("/api/status")
    ok(r.json()["status"] == "degraded" and r.json()["session_storage"] == "not_configured",
       "status reports missing Firestore configuration")
    A.FIRESTORE_CONFIGURED = True
    A.session_store.available = False
    r = c.get("/spotify/setup", params={"state": setup_state})
    ok(r.status_code == 503 and "Persistent storage is unavailable" in r.text,
       "connection setup reports Firestore availability errors")
    r = c.get("/api/status")
    ok(r.json()["session_storage"] == "unavailable" and r.json()["status"] == "degraded",
       "status reports a configured but unavailable Firestore service")
    A.session_store.available = True
    r = c.get("/spotify/setup", params={"state": setup_state})
    ok(r.status_code == 200 and "Spotify app Client ID" in r.text and "client secret" in r.text and
       'name="client_id" value=""' in r.text,
       "Spotify setup asks each user to enter their Client ID and explains PKCE")
    saved_client_id = A.SPOTIFY_CLIENT_ID
    A.SPOTIFY_CLIENT_ID = ""
    r = c.get("/spotify/setup", params={"state": setup_state})
    ok(r.status_code == 200 and 'name="client_id" value=""' in r.text,
       "bring-your-own mode does not require a server-wide Client ID")
    A.SPOTIFY_CLIENT_ID = saved_client_id
    bad_id = c.post("/spotify/setup", params={"state": setup_state}, data={"client_id": "not a valid id"})
    ok(bad_id.status_code == 400 and "Invalid Spotify Client ID" in bad_id.text,
       "invalid Spotify Client ID is rejected with a helpful error")
    r = c.post("/spotify/setup", params={"state": setup_state}, data={"client_id": "user-client-123"})
    loc = r.headers.get("location", "")
    ok(r.status_code == 302 and "accounts.spotify.com/authorize" in loc, "valid Client ID starts Spotify OAuth")
    spotify_params = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)
    ok(spotify_params["client_id"] == ["user-client-123"], "OAuth uses the user's Spotify Client ID")
    ok("ugc-image-upload" in spotify_params["scope"][0].split(), "Spotify consent includes playlist cover upload scope")
    sp_state = spotify_params["state"][0]

    r = c.get("/spotify/callback", params={"code": "SPCODE", "state": sp_state})
    loc = r.headers.get("location", "")
    q = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)
    ok(r.status_code == 302 and loc.startswith(REDIRECT) and q.get("state") == ["xyz"] and "code" in q,
       "callback returns code + original state to Claude")
    ok(SPOTIFY_CODE_FORMS[-1]["client_id"] == "user-client-123",
       "Spotify authorization-code exchange uses the user's Client ID")
    session_key = A.session_store.session_id("zohaib", "user-client-123", cid)
    stored_session = A.session_store.records[session_key]
    ok(stored_session["refresh_token"] != "SP_REFRESH" and
       A.unseal(stored_session["refresh_token"])["rt"] == "SP_REFRESH",
       "Spotify refresh token is encrypted in per-user persistent storage")
    ok("SP_REFRESH" not in loc, "Spotify refresh token is not returned through the OAuth redirect")
    code = q["code"][0]

    r = c.post("/token", data={"grant_type": "authorization_code", "code": code, "code_verifier": verifier,
                               "client_id": cid, "redirect_uri": REDIRECT})
    ok(r.status_code == 200 and "access_token" in r.json(), f"token exchange ({r.status_code} {r.text[:120]})")
    tok = r.json()
    access_data = A.unseal(tok["access_token"])
    refresh_data = A.unseal(tok["refresh_token"])
    ok("rt" not in access_data and "rt" not in refresh_data and
       access_data["sub"] == refresh_data["sub"] == "zohaib" and
       access_data["c"] == refresh_data["c"] == cid,
       "MCP tokens contain only the bound user/session identity, not Spotify refresh tokens")
    legacy_access = A.seal({
        "t": "a", "rt": "LEGACY_REFRESH", "sub": "legacy-user", "c": cid,
        "exp": int(A.time.time()) + A.ACCESS_TTL,
    })
    migrated = asyncio.run(A.provider.load_access_token(legacy_access))
    ok(migrated is not None and
       A.session_store.get_refresh_token("legacy-user", "testclient", cid) == "LEGACY_REFRESH",
       "existing encrypted client tokens migrate their Spotify refresh token into Firestore")
    records_before_restart = A.session_store.records
    A.session_store = MemorySessionStore(records_before_restart)
    ok(A.session_store.get_refresh_token("zohaib", "user-client-123", cid) == "SP_REFRESH",
       "per-user Spotify connection survives rebuilding the server-side session store")

    r = c.post("/token", data={"grant_type": "authorization_code", "code": code, "code_verifier": "wrong" * 12,
                               "client_id": cid, "redirect_uri": REDIRECT})
    ok(r.status_code == 400, "wrong PKCE verifier rejected")

    r = c.post("/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"], "client_id": cid})
    ok(r.status_code == 200 and "access_token" in r.json(), "refresh token grant")

    r = c.post("/mcp", headers=H, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    ok(r.status_code == 401, "MCP rejects requests without a token")

    AH = {**H, "Authorization": f"Bearer {tok['access_token']}"}
    r = c.post("/mcp", headers=AH, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}})
    ok(r.status_code == 200, f"initialize ({r.status_code} {r.text[:120]})")

    r = c.post("/mcp", headers=AH, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = [t["name"] for t in r.json()["result"]["tools"]]
    expected_tools = {
        "get_artist", "get_album", "get_track", "get_show", "get_episode", "get_audiobook",
        "get_saved_shows", "get_saved_episodes", "get_saved_audiobooks", "get_playlist",
        "reorder_playlist_tracks", "replace_playlist_tracks", "set_playlist_cover",
        "get_playlist_cover", "get_new_releases", "get_category", "get_recommendations",
        "get_track_audio_analysis", "check_saved_tracks", "check_followed_artists",
    }
    ok(len(names) >= 80 and expected_tools.issubset(names),
       f"tools/list returns {len(names)} tools including all added feature groups")

    r = c.post("/mcp", headers=AH, json={"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {
        "name": "get_artists", "arguments": {"artists": ["https://open.spotify.com/intl-us/artist/ART1?si=test"]}}})
    artist_calls = [call for call in CALLS if call[1].endswith("/artists")]
    ok(not r.json()["result"].get("isError") and artist_calls[-1][3]["ids"] == "ART1",
       "catalog tools normalize Spotify URLs to IDs")

    encoded_cover = base64.b64encode(b"\xff\xd8\xfftest").decode()
    r = c.post("/mcp", headers=AH, json={"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {
        "name": "set_playlist_cover", "arguments": {"playlist": "PL1", "image_base64": encoded_cover}}})
    cover_calls = [call for call in CALLS if call[1].endswith("/playlists/PL1/images") and call[0] == "PUT"]
    ok(not r.json()["result"].get("isError") and cover_calls[-1][4] == encoded_cover,
       "playlist cover uploads send base64-encoded JPEG data")

    r = c.post("/mcp", headers=AH, json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
        "name": "play_random_from_playlist", "arguments": {"playlist": "spotify:playlist:PL1", "count": 4}}})
    res = r.json()["result"]
    body = json.loads(res["content"][0]["text"]) if res.get("content") else {}
    play = [x for x in CALLS if x[1].endswith("/me/player/play")]
    ok(not res.get("isError") and play and len(play[-1][2]["uris"]) == 4, f"random playlist playback: {play[-1][2] if play else res}")
    ok(SPOTIFY_REFRESH_FORMS[-1]["client_id"] == "user-client-123",
       "Spotify token refresh uses the same user's Client ID")
    ok(A.session_store.get_refresh_token("zohaib", "user-client-123", cid) == "SP_REFRESH_ROTATED",
       "Spotify token rotation is saved back to durable per-user storage")

    r = c.post("/mcp", headers=AH, json={"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
        "name": "delete_playlist", "arguments": {"playlist": "PL1"}}})
    ok("confirm=True" in r.text, "delete_playlist refuses without confirm")

    r = c.post("/mcp", headers=AH, json={"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {
        "name": "replace_playlist_tracks", "arguments": {"playlist": "PL1", "uris": ["spotify:track:T1"]}}})
    ok("confirm=True" in r.text, "replace_playlist_tracks refuses without confirm")

    isolated_id = A.session_store.session_id("other-user", "user-client-123", cid)
    A.session_store.put_refresh_token("other-user", "user-client-123", cid, "OTHER_REFRESH")
    ok(A.session_store.get_refresh_token("zohaib", "user-client-123", cid) == "SP_REFRESH_ROTATED" and
       A.session_store.get_refresh_token("other-user", "user-client-123", cid) == "OTHER_REFRESH" and
       isolated_id != session_key,
       "Firestore session keys isolate users sharing the same Spotify app and MCP client")

    r = c.get("/")
    ok("Connected to Spotify" in r.text and "Disconnect / log out" in r.text,
       "dashboard displays this browser's saved connection and logout action")
    cookie = c.cookies.get(A.COOKIE_NAME)
    browser = A.unseal(cookie)
    r = c.get("/api/status")
    ok(r.json()["connection"] == "connected", "status endpoint reflects the current browser session")
    A.session_store.available = False
    r = c.get("/api/status")
    ok(r.json()["connection"] == "unknown" and "unavailable" in r.json()["session_storage"],
       "status avoids claiming disconnected while Firestore cannot verify the session")
    r = c.get("/")
    ok("Connection status unavailable" in r.text,
       "dashboard surfaces storage errors instead of showing a false disconnected state")
    A.session_store.available = True
    r = c.post("/spotify/disconnect", data={"csrf": "invalid"},
               headers={"Origin": "https://example.onrender.com"}, follow_redirects=False)
    ok(r.status_code == 403 and
       A.session_store.get_refresh_token("zohaib", "user-client-123", cid) == "SP_REFRESH_ROTATED",
       "logout rejects invalid CSRF tokens without deleting the user's connection")
    r = c.post("/spotify/disconnect", data={"csrf": browser["csrf"]},
               headers={"Origin": "https://example.onrender.com"},
               follow_redirects=False)
    ok(r.status_code == 303 and A.session_store.get_refresh_token("zohaib", "user-client-123", cid) is None,
       "logout deletes the user's saved Firestore session")
    ok(A.session_store.get_refresh_token("other-user", "user-client-123", cid) == "OTHER_REFRESH",
       "logout leaves other users' Firestore sessions untouched")
    ok(c.cookies.get(A.COOKIE_NAME) is None, "logout clears the browser session cookie")
    r = c.get("/api/status")
    ok(r.json()["connection"] == "disconnected", "logout returns the dashboard status to disconnected")
    invalidated = asyncio.run(A.provider.load_access_token(tok["access_token"]))
    ok(invalidated is None, "logout invalidates the user's active MCP session")

print("ALL TESTS PASSED")
