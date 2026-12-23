# Spotify MCP

Control Spotify from MCP-compatible AI clients, including Claude, ChatGPT, Gemini, and
Grok. Features include playback, search, playlists, library, podcasts, audiobooks, discovery,
and listening history.

The server stores encrypted Spotify refresh tokens in Firestore. Records are isolated by
Spotify account, Spotify app, and MCP client. Short-lived MCP access and refresh tokens
contain only the signed session identity; Spotify credentials stay server-side. The dashboard
shows the current browser's connection state and can disconnect that saved session.

## Use a shared hosted server

1. Open the service homepage and copy its MCP endpoint.
2. In your Spotify Developer Dashboard, create an app and add the exact Spotify callback
   shown on the homepage as a Redirect URI.
3. Add the MCP endpoint to your MCP-compatible AI client. During connection, enter the
   Spotify app Client ID and sign in to Spotify.
4. If the Spotify app is in Development mode, its owner must add your Spotify account to
   the app's allowed users.

Only a Spotify Client ID is needed. This server uses PKCE and does not ask for a Spotify
client secret or an AI-provider API key. Spotify's app mode, user limits, API policies, and
rate limits still apply.

This integration uses the Spotify Web API. Spotify Premium is generally required for
playback control (such as starting or skipping playback). Search, catalog, and other features
depend on Spotify account access and the API rules in effect for your app.

## Deploy your own instance

1. Deploy this repository as a Render Blueprint using `render.yaml`, or run it on another
   HTTPS-capable Python host.
2. Create a Google Cloud project, enable the Firestore API, and create a Firestore database
   in Native mode.
3. Create a service account with the Firestore User (`roles/datastore.user`) role. Keep its
   JSON key private; never commit it or share it in an issue or chat.
4. Configure `SECRET_KEY` with a stable, private random value and configure
   `FIRESTORE_PROJECT_ID` plus `FIRESTORE_CREDENTIALS_JSON` in the hosting provider's secret
   environment settings. The JSON value is the service-account key contents. On a Google
   Cloud host with Application Default Credentials, provide the project ID; Cloud Run ADC is
   detected automatically. For other ADC environments, set `FIRESTORE_USE_ADC=true`.
5. `SPOTIFY_CLIENT_ID` is no longer used as a prefilled default: each user enters their own
   Client ID during OAuth. If an older deployment used this setting, keep its value during
   migration of existing stateless tokens.
6. Set `PUBLIC_URL` to the public base URL if the host does not provide
   `RENDER_EXTERNAL_URL`.
7. Add `<PUBLIC_URL>/spotify/callback` as a Redirect URI in each Spotify app that will use
   the service.
8. Leave `ALLOWED_SPOTIFY_USER_IDS` unset for public use. If a previously deployed service
   has this variable set, remove it from the host's environment settings.

Changing `SECRET_KEY` makes previously encrypted Firestore tokens unreadable and forces
users to reconnect. Back up the key securely and keep it stable across deploys. Older tokens
from the previous stateless version are migrated to Firestore when the user next connects
with a valid MCP token; keep the old default `SPOTIFY_CLIENT_ID` configured during that
migration if those sessions used it.

For local development, install dependencies and run the mocked flow:

```sh
pip install -r requirements.txt
python test_flow.py
```

## Dashboard, status, and availability

- `GET /` shows service setup, this browser's connection status, and a disconnect action.
- `POST /spotify/disconnect` removes this browser's per-user Firestore session, invalidates
  its MCP tokens, clears the dashboard cookie, and returns the status to disconnected.
- `GET /api/status` provides non-secret service, storage-configuration, and browser-session
  status. It never returns Spotify account IDs or credentials.
- `GET /healthz` is the lightweight hosting health check.
- OAuth setup errors are shown with actionable guidance. Spotify API errors are returned to
  the MCP client as tool errors.
- Free Render instances may sleep while idle. Firestore preserves connections across restarts,
  but uninterrupted availability requires an always-on hosting plan.
- Playback commands require an active Spotify device. Open Spotify once and retry if no
  device is available.
- Spotify Premium is generally required for playback control. Other Web API features may be
  available without Premium, depending on Spotify's current account and app policies.
- Spotify may restrict some API endpoints for apps in Development mode.

## Environment variables

| Name | Purpose |
|---|---|
| `SECRET_KEY` | Required and stable; encrypts Firestore refresh tokens and signed sessions. |
| `FIRESTORE_PROJECT_ID` | Firestore project ID. |
| `FIRESTORE_CREDENTIALS_JSON` | Service-account JSON for non-GCP hosts such as Render. Keep secret. |
| `GOOGLE_APPLICATION_CREDENTIALS` | Optional service-account file path when using ADC. |
| `FIRESTORE_USE_ADC` | Set to `true` to use Application Default Credentials outside Cloud Run. |
| `PUBLIC_URL` | Optional public base URL; defaults to `RENDER_EXTERNAL_URL` or localhost. |
| `SPOTIFY_CLIENT_ID` | Legacy fallback used only when migrating older stateless tokens. |
| `ALLOWED_SPOTIFY_USER_IDS` | Optional comma-separated account allowlist; unset for public use. |
| `ALLOWED_REDIRECTS` | Optional comma-separated MCP OAuth callback allowlist additions. |
| `PORT` | Optional listening port; defaults to `10000`. |
| `KEEPALIVE_SECONDS` | Optional Render keepalive interval; set to `0` to disable. |

## License

Copyright (c) 2026 Zohaib Baig. Released under the [MIT No-AI License](LICENSE): the MIT terms plus one restriction.
You may use, copy, change and share this project, but you may not train AI models on it or feed its code to AI tools.
Because of that restriction it is not the standard MIT License and not open source by the usual definition.
