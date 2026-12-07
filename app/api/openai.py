"""OpenAI-compatible `/v1/models`, `/v1/chat/completions`, `/health`, and `/ask` routes."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
import uuid

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse

from app.attachments.loader import Attachment, load_attachment
from app.browser.interceptor import stream_slot_events
from app.browser.manager import browser_manager
from app.config import settings

router = APIRouter()


def _openai_error(
    message: str,
    status: int = 400,
    err_type: str = "invalid_request_error",
    code: str | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message, "type": err_type, "param": None, "code": code}},
    )


def require_api_key(authorization: str | None = Header(default=None)) -> JSONResponse | None:
    """Validates Bearer token when `PROXY_API_KEY` is configured."""
    key = settings.proxy_api_key.strip()
    if not key:
        return None
    auth = authorization or ""
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not hmac.compare_digest(token, key):
        return _openai_error("Incorrect API key provided.", 401, "invalid_request_error", "invalid_api_key")
    return None


def _content_to_text(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                ptype = part.get("type")
                if ptype in ("text", "input_text", "output_text"):
                    parts.append(str(part.get("text", "")))
                elif ptype == "input_audio":
                    parts.append("[audio omitted: not supported by this backend]")
        return "\n".join(p for p in parts if p)
    return str(content)


def messages_to_prompt(messages: list, json_mode: bool = False) -> str:
    """Flattens OpenAI chat history into a single prompt for Google AI Mode."""
    system_parts: list[str] = []
    convo: list[tuple[str, str]] = []

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role", "user")
        text = _content_to_text(msg.get("content")).strip()
        if role == "assistant" and msg.get("tool_calls") and not text:
            names = [
                str((tc.get("function") or {}).get("name", ""))
                for tc in msg["tool_calls"]
                if isinstance(tc, dict)
            ]
            text = f"[called tools: {', '.join(names)}]"
        if not text:
            continue

        if role in ("system", "developer"):
            system_parts.append(text)
        elif role == "assistant":
            convo.append(("Assistant", text))
        elif role in ("tool", "function"):
            convo.append(("Tool result", text))
        else:
            convo.append(("User", text))

    suffix = "\n\nRespond with only valid JSON, no markdown fences or commentary." if json_mode else ""
    if not system_parts and len(convo) == 1 and convo[0][0] == "User":
        return convo[0][1] + suffix

    out: list[str] = []
    if system_parts:
        out.append("Follow these instructions for the whole conversation:\n" + "\n\n".join(system_parts))
    if len(convo) > 1:
        history = "\n\n".join(f"{who}: {txt}" for who, txt in convo[:-1])
        out.append("Conversation so far:\n" + history)
    if convo:
        who, txt = convo[-1]
        if who == "User":
            out.append(f"Reply to this latest message:\n{txt}")
        else:
            out.append(f"{who}: {txt}\n\nContinue the conversation as the Assistant.")
    return "\n\n".join(out) + suffix


def collect_attachments(messages: list) -> list[Attachment]:
    """Extracts inline images/files from OpenAI message content arrays."""
    files: list[Attachment] = []
    seen: set[str] = set()

    def add(att: Attachment) -> None:
        digest = hashlib.sha1(att.data).hexdigest()
        if digest in seen:
            return
        seen.add(digest)
        files.append(att)
        if len(files) > settings.max_attachments:
            raise ValueError(f"At most {settings.max_attachments} attachments are allowed per request.")

    for msg in messages:
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            idx = len(files) + 1
            if ptype in ("image_url", "input_image", "image"):
                ref = part.get("image_url") or part.get("url") or ""
                url = ref.get("url") if isinstance(ref, dict) else ref
                add(load_attachment(url, index=idx, stem="image"))
            elif ptype in ("file", "input_file"):
                f = part.get("file") if isinstance(part.get("file"), dict) else part
                source = f.get("file_data") or f.get("file_url") or ""
                add(load_attachment(source, name=f.get("filename"), index=idx, stem="file"))
    return files


def _approx_tokens(text: str) -> int:
    return max(1, len(text) // 4) if text else 0


def _usage(prompt: str, completion: str) -> dict:
    p, c = _approx_tokens(prompt), _approx_tokens(completion)
    return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c}


@router.get("/health")
async def health():
    return await browser_manager.pool_status()


@router.get("/v1/models")
@router.get("/models")
async def list_models(auth_err: JSONResponse | None = Depends(require_api_key)):
    if auth_err is not None:
        return auth_err
    now = int(time.time())
    seen: set[str] = set()
    data = []
    for m in [settings.target_model_name, *settings.openai_model_aliases]:
        if m not in seen:
            seen.add(m)
            data.append({"id": m, "object": "model", "created": now, "owned_by": "google"})
    return {"object": "list", "data": data}


@router.get("/v1/models/{model_id:path}")
@router.get("/models/{model_id:path}")
async def get_model(model_id: str, auth_err: JSONResponse | None = Depends(require_api_key)):
    if auth_err is not None:
        return auth_err
    return {"id": model_id, "object": "model", "created": int(time.time()), "owned_by": "google"}


@router.post("/v1/chat/completions")
@router.post("/chat/completions")
async def chat_completions(request: Request, auth_err: JSONResponse | None = Depends(require_api_key)):
    if auth_err is not None:
        return auth_err

    try:
        payload = await request.json()
    except Exception:
        return _openai_error("Request body must be a JSON object.", 400)

    if not isinstance(payload, dict):
        return _openai_error("Request body must be a JSON object.", 400)

    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        return _openai_error("'messages' is required and must be a non-empty array.", 400)

    response_format = payload.get("response_format") or {}
    json_mode = isinstance(response_format, dict) and response_format.get("type") in (
        "json_object",
        "json_schema",
    )

    try:
        files = await asyncio.to_thread(collect_attachments, messages)
    except ValueError as exc:
        return _openai_error(str(exc), 400)

    prompt = messages_to_prompt(messages, json_mode=json_mode)
    if not prompt.strip() and files:
        prompt = "Describe the attached file(s)."
    if not prompt.strip():
        return _openai_error("No usable text content found in 'messages'.", 400)

    model = str(payload.get("model") or settings.target_model_name)
    stream = bool(payload.get("stream", False))
    stream_opts = payload.get("stream_options") or {}
    include_usage = bool(isinstance(stream_opts, dict) and stream_opts.get("include_usage"))

    slot, err = await browser_manager.prepare_slot_and_submit(prompt, force_new=True, files=files)
    if err or slot is None:
        return _openai_error(err or "Failed to submit prompt.", 500, "server_error", "backend_error")

    completion_id = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())

    if not stream:
        final_ev = None
        try:
            async for ev in stream_slot_events(slot):
                final_ev = ev
        finally:
            await browser_manager.release_slot(slot, reset_in_background=True)

        if not final_ev or final_ev.get("status") != "success":
            return _openai_error(
                (final_ev or {}).get("message") or f"Response timed out after {settings.max_wait}s.",
                504,
                "server_error",
                "timeout",
            )

        text = final_ev.get("full_text") or ""
        finish = "length" if final_ev.get("mode") == "stream_timeout_partial" else "stop"
        return {
            "id": completion_id,
            "object": "chat.completion",
            "created": created,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text, "refusal": None},
                    "finish_reason": finish,
                    "logprobs": None,
                }
            ],
            "usage": _usage(prompt, text),
            "system_fingerprint": None,
        }

    def make_sse(choices: list, usage: dict | None = None) -> str:
        body: dict = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": choices,
        }
        if include_usage:
            body["usage"] = usage
        return f"data: {json.dumps(body, ensure_ascii=False)}\n\n"

    async def event_stream():
        sent = ""
        finish = "stop"
        errored = False
        try:
            yield make_sse([{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None, "logprobs": None}])
            async for ev in stream_slot_events(slot):
                full = ev.get("full_text") or ""
                if len(full) > len(sent):
                    piece = full[len(sent):]
                    sent = full
                    yield make_sse([{"index": 0, "delta": {"content": piece}, "finish_reason": None, "logprobs": None}])
                if ev.get("done"):
                    if ev.get("status") != "success":
                        errored = True
                        err_body = {
                            "error": {
                                "message": ev.get("message") or f"Response timed out after {settings.max_wait}s.",
                                "type": "server_error",
                                "code": "timeout",
                            }
                        }
                        yield f"data: {json.dumps(err_body)}\n\n"
                    elif ev.get("mode") == "stream_timeout_partial":
                        finish = "length"
                    break

            if not errored:
                yield make_sse([{"index": 0, "delta": {}, "finish_reason": finish, "logprobs": None}])
                if include_usage:
                    yield make_sse([], usage=_usage(prompt, sent))
            yield "data: [DONE]\n\n"
        finally:
            await browser_manager.release_slot(slot, reset_in_background=True)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.get("/ask")
async def ask(q: str = Query(..., min_length=1), auth_err: JSONResponse | None = Depends(require_api_key)):
    """Thin convenience endpoint for quick curl/script queries."""
    if auth_err is not None:
        return auth_err
    slot, err = await browser_manager.prepare_slot_and_submit(q, force_new=True)
    if err or slot is None:
        return JSONResponse(status_code=500, content={"status": "error", "message": err})
    final_ev = None
    try:
        async for ev in stream_slot_events(slot):
            final_ev = ev
    finally:
        await browser_manager.release_slot(slot, reset_in_background=True)
    if not final_ev or final_ev.get("status") != "success":
        return JSONResponse(status_code=504, content=final_ev or {"status": "timeout"})
    return {"status": "success", "model": settings.target_model_name, "answer": final_ev.get("full_text", "")}
