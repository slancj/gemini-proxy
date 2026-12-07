# Gemini Proxy

Minimal stealth Patchright + FastAPI OpenAI-compatible proxy for Google Search AI Mode (`udm=50`).

## Setup & Run

```bash
cp .env.example .env
# If using Patchright/Playwright Chromium instead of /opt/google/chrome/chrome:
# CHROME_BIN=/path/to/chrome
./run.sh
```

### Endpoints
- `GET /health` — Readiness and warm page-slot pool status
- `GET /v1/models` — Lists configured model aliases (default: `4 Hydrogen`)
- `POST /v1/chat/completions` — OpenAI-compatible chat completions (streaming & non-streaming)
- `GET /ask?q=...` — Simple single-prompt query endpoint

## Known Limits & Quirks

### 8,192-Character (8 KiB) URL Prompt Limit
Initial queries are submitted via `https://www.google.com/search?udm=50&q=...` ([`app/browser/manager.py`](app/browser/manager.py)). Google silently truncates `q` at **8,192 characters** (8 KiB):
- Prompts `<= 8,192` characters are processed in full.
- Prompts `> 8,192` characters are silently cut off at character 8,192 — Google still returns HTTP 200 and answers based only on the first 8 KiB.
- Workaround: Keep single prompts `<= 8,192` characters, or pass large payloads as file attachments / follow-up turns.

### Other Notes
- **Default model**: Google AI Mode defaults to `4 Hydrogen` (`4 Hydrogen • Everyday help`), reflected in `TARGET_MODEL_NAME=4 Hydrogen`.
- **UI chrome extraction edge case**: On rare occasions when an answer container isn't matched yet, the fallback DOM scraper can pick up surrounding UI chrome (e.g. `"Shared\n0 files\n\nShow all"`).
