# AISlop

A small AI-content detector (aiornot.com style). One FastAPI service serves the JSON API and the static frontend in `frontend/`. Groq models do the analysis. No auth, no database, no cookies.

Results are AI-generated estimates and may be inaccurate. Images are processed in memory and never written to disk. Text and images are sent to Groq for analysis.

## Run locally

Needs Python 3.12. Run from the `aislop/` folder.

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements-dev.txt
copy .env.example .env      # then set GROQ_API_KEY in .env
.venv\Scripts\python -m uvicorn backend.main:app --reload --port 8000
```

On Linux/macOS use `.venv/bin/python` and `cp`. Open http://127.0.0.1:8000/. Without a key the app starts, but analysis returns 502 "Analysis service is not configured."

Tests (Groq is mocked, no network): `.venv\Scripts\python -m pytest -q`

## Environment variables

Read from the environment or `aislop/.env`.

| Variable | Default | Meaning |
|---|---|---|
| `GROQ_API_KEY` | none | Groq API key. Server side only. |
| `GROQ_VISION_MODEL` | empty | Groq model for images (must accept images). See `.env.example`. |
| `GROQ_TEXT_MODEL` | empty | Groq model for text. See `.env.example`. |
| `RATE_LIMIT` | `5/minute` | Per client IP, shared by `/text` and `/image`. |
| `BEHIND_CLOUDFLARE` | `false` | `true` reads the client IP from `CF-Connecting-IP` (Render, which is fronted by Cloudflare). `false` uses the connection's address. |

Set `BEHIND_CLOUDFLARE=true` only when every request really passes through Cloudflare. Otherwise a client can fake the header and skip the rate limit. `X-Forwarded-For` is never used for the rate-limit key (uvicorn `--proxy-headers` may still use it for the fallback peer address; Render appends the Cloudflare edge address to it). IPv6 clients are limited per /64. An invalid `RATE_LIMIT` (for example `5/min`) stops the app at startup.

## API

- `POST /text`: JSON `{"text": "..."}`, 1 to 5000 characters, not blank.
- `POST /image`: `multipart/form-data`, field `file`, PNG or JPEG, up to 10 MB. The type and the real file content (Pillow) are checked. The image is shrunk (longest side 1536 px) and re-encoded in memory before it goes to Groq.
- `GET /health` (also `HEAD`): always `200 OK`, no rate limit, no Groq call. Use it for UptimeRobot, Render and Docker.

Success (200):

```json
{"real_percent": 40, "fake_percent": 60, "description": "comment about the content"}
```

Both numbers are integers 0 to 100 and always add up to 100.

Errors always look like `{"error": "<code>", "message": "<text>"}`:

| Status | `error` | When |
|---|---|---|
| 400 | `bad_request` | Empty, corrupt or too large (in pixels) image, not really a PNG/JPEG |
| 413 | `payload_too_large` | Image over 10 MB, or `/text` body over 64 KB |
| 415 | `unsupported_media_type` | Not PNG/JPEG |
| 422 | `validation_error` | Missing field, blank text, text over 5000 characters |
| 429 | `rate_limited` | Rate limit hit (`Retry-After` header is set) |
| 502 | `upstream_error` | Groq failed, answered with invalid JSON twice, or no key is configured |
| 500 | `internal_error` | Unexpected error (generic message) |

404 (`not_found`) and 405 (`method_not_allowed`) are JSON too.

## Deploy to Render (one service)

1. Push this folder to a Git repo (if `aislop/` is a subfolder, set Root Directory to `aislop`).
2. Check the model names at https://console.groq.com/docs/models and update `render.yaml` if needed. Groq retires models often.
3. In Render choose New > Blueprint and pick the repo, or create a Python web service with the build and start commands from `render.yaml`.
4. Set `GROQ_API_KEY` in the dashboard (`sync: false`, so it is never in the repo).
5. Keep one instance and `--workers 1`: the rate-limit counters live in memory.
6. Point UptimeRobot at `/health`.

`BEHIND_CLOUDFLARE=true` is set in `render.yaml` (if you created the service by hand, add it in the dashboard). After deploying, check from two different networks that each gets its own rate limit.

## Docker

```
cp .env.example .env          # set GROQ_API_KEY; write values without quotes
docker build -t aislop .
docker run --rm -p 127.0.0.1:8000:8000 --env-file .env aislop
docker compose up --build     # same, with a read-only root filesystem
```

Keep `BEHIND_CLOUDFLARE=false` (the default) unless Cloudflare is in front, and in that case only Cloudflare may reach the container port. The image has a healthcheck on `/health`. The image was not built in the development environment (Docker was not installed).

## Security notes

- The only protection is a per-IP rate limit (`RATE_LIMIT`). There is no global limit and no per-network limit, so someone with many IPs can send more requests.
- **Set a spend limit in the Groq console.** That is the real cost safety net.
- The rate limit trusts `CF-Connecting-IP` on Render. This assumes the service cannot be reached without passing through Cloudflare; it was not verified that a client cannot bypass it.
- Requests rejected for a wrong file type or bad content still count against the limit, and so do images of 10-11 MB; files over 11 MB are rejected before the limiter and do not count. Validation errors (422) do not count.
- There is no limit on slow uploads or on how many requests run at once.
- Every response has a Content-Security-Policy, `X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer`.
- The API key is read from the environment and is never logged or sent to the browser.
