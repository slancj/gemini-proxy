"""FastAPI entrypoint with Patchright browser lifespan management."""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.openai import router as openai_router
from app.browser.manager import browser_manager


@asynccontextmanager
async def lifespan(app: FastAPI):
    await browser_manager.start()
    try:
        yield
    finally:
        await browser_manager.stop()


app = FastAPI(title="Gemini Proxy", version="0.2.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(openai_router)
