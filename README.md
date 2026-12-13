# AISlop

AI content detector (aiornot.com style). One FastAPI service serves both the JSON API and the static frontend (`frontend/`). Analysis is done by Groq models. No auth, no database, no cookies.

Results are AI-generated estimates and may be inaccurate. Uploaded images are processed in memory only and never written to disk; submitted text and images are not logged, but they are sent to Groq for analysis.

## Local setup

Requires Python 3.12. Run everything from the `aislop/` directory.

Windows (PowerShell):

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements-dev.txt
copy .env.example .env      # then edit .env and set GROQ_API_KEY
.venv\Scripts\python -m uvicorn backend.main:app --reload --port 8000
```

Linux / macOS:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
cp .env.example .env        # then edit .env and set GROQ_API_KEY
.venv/bin/python -m uvicorn backend.main:app --reload --port 8000
```

Open http://127.0.0.1:8000/. The app starts without a Groq key; analysis calls then return 502 "Analysis service is not configured."

**`TRUSTED_PROXY_COUNT` defaults to `0` (ignore `X-Forwarded-For`), which is correct for local runs and anything without a trusted proxy.** Set it to `1` only behind a proxy you control (Render, Cloudflare; `render.yaml` does) - otherwise a client talking to you directly can forge the header to get an unlimited rate-limit budget.

## Environment variables

> **Set a spend limit in the Groq console.** There is no app-wide request ceiling; the Groq spend limit is the main cost safety net, together with the per-client (`RATE_LIMIT`) and per-network (`NETWORK_RATE_LIMIT*`) limits.

Read from the process environment or `aislop/.env`. Invalid values make the app fail at startup.

| Variable | Default | Description |
|---|---|---|
| `GROQ_API_KEY` | (none) | Groq API key. Server-side only. Without it analysis returns 502. |
| `GROQ_VISION_MODEL` | (empty) | Groq model for images (must accept image input). Example in `.env.example`. |
| `GROQ_TEXT_MODEL` | (empty) | Groq model for text. Example in `.env.example`. |
| `RATE_LIMIT` | `5/minute` | slowapi limit per client IP, shared by `/text` and `/image`. Validated at startup. Requests whose body times out (408), is too large (413) or is abandoned (client hangs up) before the body is complete also spend one unit; a successful analysis spends exactly one. The per-client unit is spent when the request reaches the route (invalid requests that fail schema validation cost nothing). |
| `NETWORK_RATE_LIMIT` | `60/hour` | Budget per IPv6 /56 network: limits how much Groq spend a single network can cause. Over it: 429 `rate_limited` ("...from your network"). Spent right before the Groq call; also charged for 408/413/abandoned bodies. |
| `NETWORK_RATE_LIMIT_IPV4` | `200/hour` | Same for an IPv4 /24. Higher than the IPv6 one because a /24 is a small, often shared allocation (campus/NAT): with 60/hour one client could lock its 253 neighbours out. |
| `CORS_ORIGINS` | (empty) | Comma-separated exact frontend origins (`https://host[:port]`, no path; a trailing slash is stripped, `*` is rejected at startup). Empty = no CORS middleware at all (same-origin, the default). See "Deploying frontend and backend separately". |
| `TRUSTED_PROXY_COUNT` | `0` | `0` = ignore `X-Forwarded-For` (use when no proxy). `>0` = read the client IP from it. |
| `TRUSTED_PROXY_CIDRS` | private ranges + Cloudflare edge ranges (not the Workers egress range) | Proxy networks skipped when walking `X-Forwarded-For` from the right; the first entry outside them is the client. Setting it replaces the default. |
| `MAX_CONCURRENT_UPLOADS` | `4` | Max `/image` requests in the decode + Groq stage at once (extra ones get 503 `busy`). Held only after the body is fully received, so slow uploads cannot occupy it. |
| `MAX_INFLIGHT_BODY_BYTES` | `50331648` (48 MB) | Total `/image` body bytes buffered in RAM at once (counted as they arrive). Over it: 503 `busy`. A slow dripper holds few bytes. |
| `MAX_INFLIGHT_POSTS` | `100` | Total in-flight `POST /text` + `/image`. Keep well below uvicorn `--limit-concurrency` (200): over it the app answers a JSON 503 `busy` and the page (`GET /`) keeps working. |
| `MAX_CONCURRENT_PER_KEY_IMAGE` / `_TEXT` | `1` / `2` | In-flight requests per client (IPv4 address or IPv6 **/56**; else 429 `upload_in_progress` / `request_in_progress`). |
| `TEXT_READ_TIMEOUT_SECONDS` | `15` | Total time cap for receiving a `/text` body (max 100 KB) (408). |
| `GROQ_TIMEOUT_SECONDS` | `30` | Timeout for Groq calls. |
| `UPLOAD_READ_TIMEOUT_SECONDS` | `120` | Hard cap on the total time to receive a POST body (408). 120 s lets a full 10 MB image through at ~0.7 Mbit/s upstream (typical photos are much smaller); the frontend gives up after 200 s (it must stay above this + decode + 2 x `GROQ_TIMEOUT_SECONDS`). Raise it if slow users are cut off, but every second is held-open time for an attacker. |
| `UPLOAD_IDLE_TIMEOUT_SECONDS` | `10` | Max silence between body chunks and before the first byte (408). |
| `UPLOAD_MIN_BYTES_PER_SECOND` | `16384` | Minimum body transfer rate, checked per sliding 10 s window (a fast burst cannot buy a slow drip afterwards) (408). `0` disables. |
| `GROQ_MAX_COMPLETION_TOKENS` | `2048` | Output cap per Groq call (reasoning tokens count for reasoning models). `reasoning_effort=low` is sent only to `openai/gpt-oss*` models. |

IPv6 clients are rate-limited per /64 network; in-flight caps and the per-network budget use the /56 (a /48 holds hundreds of unrelated households).

## Tests

```
.venv\Scripts\python -m pytest -q        # Windows
.venv/bin/python -m pytest -q            # Linux / macOS
```

Groq is mocked in every test; no network calls are made.

## API

### `POST /text`
JSON body `{"text": "..."}`: 1 to 5000 characters (Unicode code points), not blank.

### `POST /image`
`multipart/form-data` with field `file`: PNG or JPEG, up to 10 MB. Content type and real file content (Pillow) are both checked. The image is downscaled (long side up to 1536 px) and re-encoded as JPEG in memory before being sent to Groq. Decoding is serialized (one image at a time); images with an alpha channel (RGBA/LA) are limited to 12 megapixels, others to 24; progressive or multi-scan (non-interleaved) JPEGs, including MPO files, are limited to 10 megapixels (CMYK or non-4:2:0 RGB) or 18 megapixels (others).

### Success response (200)
```json
{"real_percent": 40, "fake_percent": 60, "description": "comment about the content"}
```
Both percentages are integers 0-100 and always sum to 100 (normalized on the server).

### Errors
All errors have the body `{"error": "<code>", "message": "<text>"}`.

| Status | `error` | When |
|---|---|---|
| 400 | `bad_request` | Empty file, unreadable/corrupt image, too many pixels (over 24 MP), malformed JSON body |
| 408 | `request_timeout` | The request body stalled (`UPLOAD_IDLE_TIMEOUT_SECONDS`), was too slow (`UPLOAD_MIN_BYTES_PER_SECOND`) or took longer than `UPLOAD_READ_TIMEOUT_SECONDS`. Costs one rate-limit unit |
| 413 | `payload_too_large` | Image over 10 MB or request body over the limit |
| 415 | `unsupported_media_type` | Not PNG/JPEG |
| 422 | `validation_error` | Missing field, blank text, text over 5000 characters |
| 429 | `rate_limited` | Per-client rate limit exceeded (`Retry-After` header set) |
| 429 | `upload_in_progress` | You already have an `/image` request in flight (one per client at a time) |
| 429 | `request_in_progress` | You already have 2 `/text` requests in flight |
| 499 | `client_closed_request` | Only appears in logs: the client disconnected and the Groq call was cancelled |
| 503 | `busy` | Too many in-flight POSTs, buffered upload bytes or concurrent decode/Groq stages (`Retry-After` header set); also returned (as plain text) by uvicorn when `--limit-concurrency 200` is exceeded |
| 502 | `upstream_error` | Groq failed, returned invalid JSON twice, or is not configured |
| 500 | `internal_error` | Unexpected error (generic message) |

## Docker

The `Dockerfile` (Python 3.12 slim, non-root user, runtime deps only) starts a single-worker uvicorn command equivalent to `render.yaml`'s (without `--forwarded-allow-ips`). `GROQ_API_KEY` is passed at runtime only; `.env` is excluded from the image by `.dockerignore`.

```
cp .env.example .env                                  # Windows: copy .env.example .env ; then set GROQ_API_KEY
docker build -t aislop .
docker run --rm -p 127.0.0.1:8000:8000 --env-file .env aislop
docker compose up --build                             # same thing, read-only root fs, no capabilities
```

Write `.env` values without quotes (`docker run --env-file` takes quotes literally and the Groq key would be rejected). Compose needs version 2.24 or newer (a missing `.env` is tolerated; the app then starts without a key and analyses return 502). Both commands publish the port on loopback only. Open http://127.0.0.1:8000/. The container listens on `$PORT` (default 8000) and has a healthcheck on `GET /health` (no Groq call, no rate-limit budget).

### Health endpoint

`GET /health` and `HEAD /health` always answer `200` (`OK` for GET, no body for HEAD, `Cache-Control: no-store`). It touches no config, disk or network, is not rate limited and spends no budget. Use it for UptimeRobot (its default HTTP(s) monitor sends HEAD), Render (`healthCheckPath` in `render.yaml`) and the Docker `HEALTHCHECK`.

- **Single worker.** Rate-limit counters are in memory, so keep `--workers 1` and one container instance.
- **Behind a reverse proxy.** `TRUSTED_PROXY_COUNT` defaults to `0` (`X-Forwarded-For` ignored), which is correct when clients reach the container directly. Behind a proxy you control, run with `-e TRUSTED_PROXY_COUNT=1` (and `TRUSTED_PROXY_CIDRS` if the proxy chain is not in the defaults) and `-e FORWARDED_ALLOW_IPS=<proxy address or CIDR>` if the proxy is not on the container's loopback (default: `127.0.0.1,::1`). **If `TRUSTED_PROXY_COUNT=1`, the container port must be reachable only from the proxy** (`-p 127.0.0.1:8000:8000` or a Docker network shared only with the proxy). Docker-published ports bypass the host firewall (ufw/firewalld); otherwise a direct client can send a different `X-Forwarded-For` per request and get an unlimited rate-limit budget. Never use `FORWARDED_ALLOW_IPS=*`: it only affects uvicorn's client address/scheme (the app's fallback peer, `scope["client"]`), and with `*` uvicorn takes the client-controlled left-most `X-Forwarded-For` entry. The rate-limit key itself is determined by `TRUSTED_PROXY_COUNT` (and `TRUSTED_PROXY_CIDRS`). Note that `.env` values reach the container through `--env-file`, so keep `TRUSTED_PROXY_COUNT=0` there unless you really are behind a proxy.
- Render can also deploy from this Dockerfile (`runtime: docker`), but the current `render.yaml` uses the Python runtime and is unchanged.
- The image has not been built in this repo's development environment (Docker was not installed there); run the build once before relying on it.

## Deploying to Render (manual)

Nothing in this repo deploys itself. Steps:

1. Push the `aislop/` folder to a Git repository (if `aislop/` is a subfolder of the repo, set the service Root Directory to `aislop`).
2. Re-check the model names at https://console.groq.com/docs/models. Groq retires models often and the default vision model is a Preview model. Update `GROQ_VISION_MODEL` / `GROQ_TEXT_MODEL` in `render.yaml` or the Render dashboard if needed.
3. In Render choose New > Blueprint and select the repository (it reads `render.yaml`), or create a Web Service by hand: runtime Python, build `pip install -r requirements.txt`, start command as in `render.yaml`.
4. Set the secret `GROQ_API_KEY` in the dashboard (it is `sync: false`, so it is never stored in the repo).
5. Keep the instance count at 1.

Start command (from `render.yaml`):
```
uvicorn backend.main:app --host 0.0.0.0 --port $PORT --proxy-headers --forwarded-allow-ips="127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16" --workers 1 --limit-concurrency 200 --timeout-keep-alive 5
```

`--forwarded-allow-ips` is limited to private ranges so that only the proxy hop may rewrite uvicorn's notion of the client address. The app does not rely on it: it walks `X-Forwarded-For` itself (an unparseable entry maps to one shared bucket, never to a client-controlled address).

### Verify the client IP after deploying (required)
The rate limit is only as good as the client IP it sees. The default trust model assumes the client is the first `X-Forwarded-For` entry, walking from the right, that is not in `TRUSTED_PROXY_CIDRS`. Render's actual proxy chain was not verified before deployment, so check it:

1. Temporarily log the raw `X-Forwarded-For` (and `CF-Connecting-IP`, if present) of a request.
2. Send requests from two different networks (e.g. home Wi-Fi and a phone on mobile data).
3. Confirm each network's own public IP is the first untrusted entry from the right, and that the two networks are counted separately. Also try sending a forged `X-Forwarded-For: 1.2.3.4` yourself and confirm it does not change which bucket you land in.
4. If all users share one bucket, or forging works, adjust `TRUSTED_PROXY_CIDRS` (and remove the temporary logging).

### Security headers
Every response carries a `Content-Security-Policy` (`default-src 'self'`, `frame-ancestors 'none'`, `style-src 'self'`; the frontend has no inline styles, scripts or handlers), `X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer`.

### Deploying frontend and backend separately
The simplest option (and the default) is one service serving both, with `CORS_ORIGINS` empty. If the frontend lives on another origin (e.g. a static host):

1. Backend env: `CORS_ORIGINS=https://<frontend-origin>` - the exact origin (scheme + host [+ port]), no path, no trailing slash; comma-separated for several. On Render set it in the dashboard (`render.yaml` declares it with `sync: false`). Credentials are never allowed; only `POST`/`GET`/`HEAD`/`OPTIONS` and the `Content-Type` header; `Retry-After` is exposed so the frontend can read it on 429/503. CORS headers are on every response for an allowed origin, including errors; preflights are answered without touching the rate limits.
2. Point the frontend at the backend URL with the `API_BASE_URL` environment variable on the **frontend host** (see "Frontend host settings" below). The browser cannot read environment variables, so a tiny dependency-free Node script (`frontend/scripts/generate-config.mjs`, Node 18+) runs as the host's build command and writes `frontend/config.js` from it. Unset or empty `API_BASE_URL` means same-origin mode, which is what the committed default `config.js` and the Docker image use.
3. The backend's `Content-Security-Policy` and other security headers only apply to pages the backend itself serves. Configure the static host to send equivalent headers on the frontend pages, with the backend origin allowed in `connect-src`:
   ```
   Content-Security-Policy: default-src 'self'; img-src 'self' blob: data:; style-src 'self'; script-src 'self'; connect-src 'self' https://<backend-origin>; frame-ancestors 'none'; base-uri 'none'; form-action 'self'
   X-Content-Type-Options: nosniff
   Referrer-Policy: no-referrer
   ```
4. Rate limiting is unchanged: browsers call the backend directly, so keep `TRUSTED_PROXY_COUNT=1` behind Render's proxy.

#### Frontend host settings
The repo root is the app root (the folder that contains `backend/` and `frontend/`).

| Setting | Value |
|---|---|
| Root directory | repo root (the folder containing `backend/` and `frontend/`) |
| Build command | `node frontend/scripts/generate-config.mjs` |
| Publish directory | `frontend` |
| Environment variable | `API_BASE_URL=https://<backend-origin>` |
| Backend (other host) | `CORS_ORIGINS=https://<frontend-origin>` |

`API_BASE_URL` must be an origin only: `https://` (plain `http://` is accepted only for `localhost`, `127.0.0.1` and `[::1]`), no path, query, fragment or credentials. A trailing slash is stripped. An invalid value fails the build with a message; an empty one prints a notice and keeps same-origin mode. The script locates `config.js` relative to itself, so the host's working directory does not matter. Set `NODE_VERSION`/the Node version in the host to 18 or newer if its default is older.

- **Render Static Site:** Build Command `node frontend/scripts/generate-config.mjs`, Publish Directory `frontend`, add `API_BASE_URL` under Environment.
- **Netlify:** Build command `node frontend/scripts/generate-config.mjs`, Publish directory `frontend`, add `API_BASE_URL` under Site configuration, Environment variables.
- **Vercel:** Framework Preset "Other", Build Command `node frontend/scripts/generate-config.mjs`, Output Directory `frontend`, add `API_BASE_URL` under Settings, Environment Variables.
- **Cloudflare Pages:** Build command `node frontend/scripts/generate-config.mjs`, Build output directory `frontend`, add `API_BASE_URL` under Settings, Variables.

Set the security headers from step 3 in the host's own header configuration (each host has one; check its documentation for the exact file or setting).

Notes:
- The backend URL is not a secret: it is visible in the browser's network tab. The variable only avoids editing code per environment.
- `GROQ_API_KEY` lives only on the backend. Never put it (or any secret) in a frontend environment variable: everything written to `config.js` is public.
- `CORS_ORIGINS` (set on the backend) must equal the frontend's exact origin; restart or redeploy the backend after changing it.
- Do not commit a non-default `frontend/config.js`; the build overwrites it on the static host.
- If the backend is unreachable or CORS is misconfigured, the browser blocks the call and the UI shows "Something went wrong while analyzing. Check your connection and try again." Check the browser console for the CORS error.

### Measure after deploying (slow bodies)
Slow/stalled request bodies are cut off by the app (408 after 10 s of silence, 60 s total for images / 15 s for `/text`, minimum 16 KB/s per 10 s window; hanging up early is charged too) and charged to the sender, but it was not verified whether Render's proxy / Cloudflare buffer request bodies before they reach uvicorn. After deploying, open a connection with `Content-Length: 1000` and send only a few bytes, and check from the logs whether the app sees the stalled request at all. Raw idle TCP connections that never send a request are not timed out by uvicorn; `--limit-concurrency 200` is only a backstop for them.

## Limitations

- Rate-limit counters are in memory and per process. Run a single worker (`--workers 1`) and a single instance; with more, each one keeps its own counters and the effective limit multiplies. Counters reset on restart.
- The limit is shared by `/text` and `/image`, per client IP.
- Groq model names are not hard-coded; they come from the environment and can stop working when Groq retires them.
- Results are estimates from a language model, not proof.
