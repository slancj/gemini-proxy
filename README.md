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

### 8,192-Character (8 KiB) Per-Turn Input Cap
Google AI Mode caps single-turn queries at **8,192 characters** (8 KiB):
- Regular text prompts are typed into the AI Mode input box via `send_chat_message`, while single-image `lens_direct_upload` requests use `https://www.google.com/search?udm=50&q=...` (falling back to `send_chat_message` if URL encoding pushes `q` past 7,800 chars).
- Prompts longer than `MAX_TURN_CHARS` (`7500` by default in [`app/config.py`](app/config.py)) are **automatically chunked** into multi-turn `[Part i/N]` messages on the same browser slot so the full input reaches the model without silent truncation.

### Other Notes
- **Default model**: Google AI Mode defaults to `4 Hydrogen` (`4 Hydrogen • Everyday help`), reflected in `TARGET_MODEL_NAME=4 Hydrogen`.
- **UI chrome extraction edge case**: On rare occasions when an answer container isn't matched yet, the fallback DOM scraper can pick up surrounding UI chrome (e.g. `"Shared\n0 files\n\nShow all"`).
