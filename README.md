# Gemini Proxy

Minimal stealth Patchright + FastAPI OpenAI-compatible proxy for Google Search AI Mode (`udm=50`).

## Setup & Run

```sh
cp .env.example .env
# If using Patchright/Playwright Chromium instead of /opt/google/chrome/chrome:
# CHROME_BIN=/path/to/chrome
./run.sh
```

On NixOS, enter the reproducible dev shell (provides `chromium`, `Xvfb`, `xdpyinfo`, `libstdc++.so.6`, and `uv`):

```sh
nix develop -c ./run.sh
```

## API Endpoints

| Endpoint | Description |
|---|---|
| `GET /health` | Readiness, `browser_alive`, login state, slot statuses, and live counters |
| `GET /metrics` | Request/failure/CAPTCHA/restart/queue-drop/thread-reap counters (auth-protected if `PROXY_API_KEY` is set) |
| `GET /v1/models` | Lists `TARGET_MODEL_NAME` and configured `OPENAI_MODEL_ALIASES` |
| `GET /v1/models/{id}` | Returns model info, or `404 model_not_found` for unknown IDs |
| `POST /v1/chat/completions` | OpenAI-compatible chat completions (streaming SSE & non-streaming, attachments, JSON mode, tool calling, `stop` sequences, thread pinning) |
| `DELETE /v1/threads/{id}` | Unpins and closes (if excess) a live thread tab (`404` if not found) |
| `GET /ask?q=...` | Simple single-prompt query endpoint |

### Error codes
Errors follow OpenAI's JSON error envelope:
- `401 invalid_api_key` — invalid/missing Bearer token when `PROXY_API_KEY` is set
- `404 model_not_found` / `thread_not_found`
- `413 payload_too_large` — request body exceeds `MAX_REQUEST_BYTES` (default 64 MB)
- `429 rate_limit_captcha` / `circuit_open` — Google CAPTCHA/unusual-traffic block (includes `Retry-After` when circuit breaker trips)
- `502 attach_failed` / `auth_required` / `send_failed`
- `503 pool_timeout` / `browser_unhealthy` / `consent_required`
- `504 timeout` / `chunk_timeout`

## Features & Behavior

### Live DOM streaming (Patchright isolated world)
Patchright executes `add_init_script()` in an isolated world (and Google's CSP blocks inline `<script>` injection), so main-world `fetch`/`XHR` hooks don't see `/async/folif` traffic under Patchright. `stream_slot_events()` automatically polls the live DOM (`0.12s` interval) whenever no push `/async/folif` events arrive, isolating top-level answer blocks (excluding user-prompt chrome like `Copied`/`Copy`/`Edit`) and fast-finishing as soon as Google enables `Copy text` / `Good response` / `Bad response`.

Each request is also stamped with a monotonically increasing `event_epoch` so late events from a prior turn never contaminate a new response, and HTML parsing is debounced via `PARSE_MIN_INTERVAL` (default `0.08s`).

### Structured outputs (`response_format`), tool calling & `stop` sequences
- **JSON mode (`json_object` / `json_schema`):** appends a search-safe JSON phrasing instruction, strips markdown code fences, extracts the top-level JSON object/array, validates basic `type` and `required` schema keys, and runs one in-thread repair turn when `x-gemini-thread-id` is provided.
- **Tool calling (`tools` / `tool_choice`):** prompt-based shim injecting JSON schemas and parsing `<tool_call>{...}</tool_call>` blocks into OpenAI `tool_calls` (streaming and non-streaming, with partial `<tool_call>` prefix holdback). *Caveat:* because Google AI Mode is a consumer search-backed UI, tool-call compliance is non-deterministic—it may answer searchable questions directly or refuse unknown private tools.
- **`stop` sequences:** truncates at the earliest matching stop string in both streaming and non-streaming modes (clicking Google's Stop button on stream match).

### Multi-turn threads
Pass `x-gemini-thread-id: <id>` (or `user` when `ALLOW_USER_AS_THREAD_ID=true`) to pin follow-ups onto the same browser tab. Pass `"new_thread": true` to reset it, or `DELETE /v1/threads/{id}` to close/unpin it. Expired threads past `THREAD_TTL_SECONDS` are reaped automatically every 60s.

### Attachments & 8,192-character per-turn cap
- Inline images/files support `data:` URIs, base64, and SSRF-safe remote `http(s)://` URLs (single DNS lookup pinned to a global IP, no redirects, no ambient proxies).
- Oversized prompts past `MAX_TURN_CHARS` (`7500`) auto-attach as `context.txt` when `AUTO_ATTACH_LONG_PROMPT=true`, falling back to `[Part i/N]` multi-turn chunking if upload fails.
- Images are checked against `LENS_MAX_IMAGE_PIXELS` (`40,000,000`) before decoding.

### Resilience & Diagnostics
- **Watchdog auto-restart:** relaunches Chromium/Xvfb automatically if the context crashes (`HEALTH_CHECK_RESTART=true`).
- **Circuit breaker:** pauses requests with `429` + `Retry-After` after `CIRCUIT_BREAKER_THRESHOLD` (`3`) consecutive CAPTCHA blocks for `CIRCUIT_BREAKER_COOLDOWN` (`60s`).
- **Web-results fallback recovery:** when Google AI Mode responds to Turn 1 with a `"10 sites\nHere are top web results for exploring this topic:"` SERP list instead of generating an answer, the proxy buffers it (never leaking the links in SSE streams), sends one automatic in-thread follow-up (`WEB_FALLBACK_FOLLOWUP_PROMPT`), and increments `web_fallback_retries` in `/metrics` (`AUTO_FOLLOWUP_ON_WEB_FALLBACK=true`).
- **Failure snapshots:** set `DEBUG_SNAPSHOT_DIR=./debug_snapshots` to save truncated DOM HTML, metadata JSON, and PNG screenshots on stream timeouts and submit failures (disabled by default).

## Testing

```sh
# On NixOS, ensure libstdc++.so.6 is on LD_LIBRARY_PATH (or run inside `nix develop`):
LD_LIBRARY_PATH=/run/current-system/sw/share/nix-ld/lib .venv/bin/pytest -v
```
