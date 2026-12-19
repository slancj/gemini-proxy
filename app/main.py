"""FastAPI entrypoint with Patchright browser lifespan management."""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.openai import router as openai_router
from app.browser.manager import browser_manager
from app.config import settings


@asynccontextmanager
async def lifespan(app: FastAPI):
    if settings.host in ("0.0.0.0", "::") and not settings.proxy_api_key.strip():
        print(
            "[SECURITY] WARNING: Listening on all interfaces with no PROXY_API_KEY configured. "
            "Set PROXY_API_KEY or HOST=127.0.0.1 for non-local exposure."
        )
    await browser_manager.start()
    try:
        yield
    finally:
        await browser_manager.stop()


app = FastAPI(title="Gemini Proxy", version="0.2.0", lifespan=lifespan)


@app.middleware("http")
async def limit_request_body_size(request: Request, call_next):
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > settings.max_request_bytes:
        limit_mb = settings.max_request_bytes // (1024 * 1024)
        return JSONResponse(
            status_code=413,
            content={
                "error": {
                    "message": f"Request body exceeds the {limit_mb} MB limit.",
                    "type": "invalid_request_error",
                    "param": None,
                    "code": "payload_too_large",
                }
            },
        )
    return await call_next(request)


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(openai_router)
