"""End-to-end test of the hosted server with Spotify mocked out. Run: python test_flow.py"""
import base64, hashlib, json, os, secrets, sys, urllib.parse

os.environ.update(SPOTIFY_CLIENT_ID="testclient", PUBLIC_URL="https://example.onrender.com",
                  SECRET_KEY="test-secret", ALLOWED_SPOTIFY_USER_IDS="zohaib")

import httpx
from starlette.testclient import TestClient

import app as A

CALLS = []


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
    return fake_response(200, {"access_token": "SP_ACCESS", "refresh_token": "SP_REFRESH", "expires_in": 3600})


class FakeAsync:
    def __init__(self, *a, **k): pass
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    async def post(self, url, data=None, **kw):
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
    ok(r.status_code == 302 and "accounts.spotify.com/authorize" in loc, "authorize redirects to Spotify login")
    spotify_params = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)
    ok("ugc-image-upload" in spotify_params["scope"][0].split(), "Spotify consent includes playlist cover upload scope")
    sp_state = spotify_params["state"][0]

    r = c.get("/spotify/callback", params={"code": "SPCODE", "state": sp_state})
    loc = r.headers.get("location", "")
    q = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)
    ok(r.status_code == 302 and loc.startswith(REDIRECT) and q.get("state") == ["xyz"] and "code" in q,
       "callback returns code + original state to Claude")
    code = q["code"][0]

    r = c.post("/token", data={"grant_type": "authorization_code", "code": code, "code_verifier": verifier,
                               "client_id": cid, "redirect_uri": REDIRECT})
    ok(r.status_code == 200 and "access_token" in r.json(), f"token exchange ({r.status_code} {r.text[:120]})")
    tok = r.json()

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

    r = c.post("/mcp", headers=AH, json={"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
        "name": "delete_playlist", "arguments": {"playlist": "PL1"}}})
    ok("confirm=True" in r.text, "delete_playlist refuses without confirm")

    r = c.post("/mcp", headers=AH, json={"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {
        "name": "replace_playlist_tracks", "arguments": {"playlist": "PL1", "uris": ["spotify:track:T1"]}}})
    ok("confirm=True" in r.text, "replace_playlist_tracks refuses without confirm")

print("ALL TESTS PASSED")
