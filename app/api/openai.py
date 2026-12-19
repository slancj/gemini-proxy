"""OpenAI-compatible `/v1/models`, `/v1/chat/completions`, `/health`, and `/ask` routes."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import time
import uuid

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse

from app.api.format import (
    apply_stop_sequences,
    normalize_stop_sequences,
    validate_json_response,
)
from app.api.tools import extract_tool_names, format_tools_prompt, parse_tool_calls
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
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message, "type": err_type, "param": None, "code": code}},
        headers=headers,
    )


def _known_models() -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for m in [settings.target_model_name, *settings.openai_model_aliases]:
        if m not in seen:
            seen.add(m)
            out.append(m)
    return out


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

    suffix = "\n\nFormat your answer strictly as a single valid JSON object with no other text." if json_mode else ""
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


_NO_RESPONSE_MSG = "It looks like there's no response available for this search. Try asking something else."
_WEB_RESULTS_FALLBACK_RE = re.compile(
    r"^\s*(?:\d+\s+sites?\s*\n+)?Here are (?:the )?top web results for exploring this topic:",
    re.IGNORECASE,
)
_WEB_RESULTS_PREFIX_RE = re.compile(
    r"^\s*(?:\d{1,3}(?:\s+s(?:i(?:t(?:e(?:s)?)?)?)?)?(?:\nH(?:e(?:r(?:e)?)?)?)?|Here(?:\s+are)?)$",
    re.IGNORECASE,
)


def _is_no_response_fallback(text: str) -> bool:
    cleaned = (text or "").strip()
    return bool(cleaned) and cleaned.startswith("It looks like there's no response available for this search")


def _is_web_results_fallback(text: str) -> bool:
    return bool(text and _WEB_RESULTS_FALLBACK_RE.match(text))


def _might_be_web_results_fallback(text: str) -> bool:
    cleaned = (text or "").strip()
    if not cleaned:
        return False
    if _is_web_results_fallback(cleaned):
        return True
    if _WEB_RESULTS_PREFIX_RE.match(cleaned):
        return True
    # Also hold while the opening line of "10 sites\nHere are ..." is still streaming in.
    head = "here are top web results for exploring this topic:"
    stripped_sites = re.sub(r"^\d+\s+sites?\s*\n+", "", cleaned, flags=re.IGNORECASE).lower()
    if stripped_sites and (head.startswith(stripped_sites) or stripped_sites.startswith("here are the top web results")):
        return True
    return False


async def _retry_no_response_if_needed(slot) -> bool:
    retry_q = getattr(slot, "last_submitted_query", "")
    if not isinstance(retry_q, str) or not retry_q.strip():
        return False
    slot.clear_queue()
    sync_epoch = getattr(browser_manager, "_sync_epoch", None)
    if callable(sync_epoch):
        await sync_epoch(slot)
    await asyncio.sleep(0.5)
    return await browser_manager.send_chat_message(slot, retry_q)


async def _retry_web_fallback_if_needed(slot) -> bool:
    followup = settings.web_fallback_followup_prompt.strip()
    if not followup:
        return False
    slot.clear_queue()
    sync_epoch = getattr(browser_manager, "_sync_epoch", None)
    if callable(sync_epoch):
        await sync_epoch(slot)
    browser_manager.record_metric("web_fallback_retries")
    return await browser_manager.send_chat_message(slot, followup)


def _partial_tag_prefix_len(text: str, tag: str = "<tool_call>") -> int:
    """Returns trailing length matching a proper prefix of `tag` (case-insensitive)."""
    lower = text.lower()
    max_check = min(len(lower), len(tag) - 1)
    for k in range(max_check, 0, -1):
        if lower.endswith(tag[:k]):
            return k
    return 0


@router.get("/health")
async def health():
    return await browser_manager.pool_status()


@router.get("/metrics")
async def metrics(auth_err: JSONResponse | None = Depends(require_api_key)):
    if auth_err is not None:
        return auth_err
    return browser_manager.metrics()


@router.delete("/v1/threads/{thread_id}")
@router.delete("/threads/{thread_id}")
async def delete_thread(thread_id: str, auth_err: JSONResponse | None = Depends(require_api_key)):
    if auth_err is not None:
        return auth_err
    removed = await browser_manager.delete_thread(thread_id)
    if not removed:
        return _openai_error(f"Thread '{thread_id}' not found.", 404, "invalid_request_error", "thread_not_found")
    return {"id": thread_id, "object": "thread.deleted", "deleted": True}


@router.get("/v1/models")
@router.get("/models")
async def list_models(auth_err: JSONResponse | None = Depends(require_api_key)):
    if auth_err is not None:
        return auth_err
    now = int(time.time())
    data = [{"id": m, "object": "model", "created": now, "owned_by": "google"} for m in _known_models()]
    return {"object": "list", "data": data}


@router.get("/v1/models/{model_id:path}")
@router.get("/models/{model_id:path}")
async def get_model(model_id: str, auth_err: JSONResponse | None = Depends(require_api_key)):
    if auth_err is not None:
        return auth_err
    if model_id not in _known_models():
        return _openai_error(f"The model '{model_id}' does not exist.", 404, "invalid_request_error", "model_not_found")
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
    tools = payload.get("tools")
    tool_choice = payload.get("tool_choice")
    tools_block = format_tools_prompt(tools, tool_choice)
    allowed_tool_names = extract_tool_names(tools) if tools_block else []
    stop_sequences = normalize_stop_sequences(payload.get("stop"))

    try:
        files = await asyncio.to_thread(collect_attachments, messages)
    except ValueError as exc:
        return _openai_error(str(exc), 400)

    prompt = messages_to_prompt(messages, json_mode=json_mode)
    if tools_block:
        prompt = f"{tools_block}\n\n{prompt}" if prompt.strip() else tools_block
    if not prompt.strip() and files:
        prompt = "Describe the attached file(s)."
    if not prompt.strip():
        return _openai_error("No usable text content found in 'messages'.", 400)

    model = str(payload.get("model") or settings.target_model_name)
    stream = bool(payload.get("stream", False))
    stream_opts = payload.get("stream_options") or {}
    include_usage = bool(isinstance(stream_opts, dict) and stream_opts.get("include_usage"))
    user_thread = str(payload.get("user") or "") if settings.allow_user_as_thread_id else ""
    thread_id = str(request.headers.get("x-gemini-thread-id") or user_thread).strip() or None
    new_thread = bool(payload.get("new_thread", False))
    latest_prompt = messages_to_prompt([messages[-1]], json_mode=json_mode) if len(messages) > 1 else prompt
    if tools_block and len(messages) > 1:
        latest_prompt = f"{tools_block}\n\n{latest_prompt}"
    target_model = settings.target_model_name if model in settings.openai_model_aliases else model

    slot, err = await browser_manager.prepare_slot_and_submit(
        prompt,
        force_new=(thread_id is None or new_thread),
        files=files,
        thread_id=thread_id,
        new_thread=new_thread,
        latest_query=latest_prompt,
        model=target_model,
    )
    if err or slot is None:
        status = getattr(err, "status_code", 500)
        err_type = getattr(err, "err_type", "server_error")
        code = getattr(err, "code", "backend_error")
        retry_after = getattr(err, "retry_after", None)
        headers = {"Retry-After": str(retry_after)} if retry_after else None
        return _openai_error(str(err or "Failed to submit prompt."), status, err_type, code, headers=headers)

    completion_id = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())

    if not stream:
        final_ev = None
        succeeded = False
        web_fallback_tried = False
        try:
            for attempt in range(3):
                final_ev = None
                async for ev in stream_slot_events(slot):
                    final_ev = ev
                txt_now = (final_ev or {}).get("full_text") or ""
                if (
                    attempt < 2
                    and final_ev
                    and final_ev.get("status") == "success"
                    and _is_no_response_fallback(txt_now)
                    and await _retry_no_response_if_needed(slot)
                ):
                    continue
                if (
                    not web_fallback_tried
                    and settings.auto_followup_on_web_fallback
                    and final_ev
                    and final_ev.get("status") == "success"
                    and _is_web_results_fallback(txt_now)
                    and await _retry_web_fallback_if_needed(slot)
                ):
                    web_fallback_tried = True
                    continue
                break
            succeeded = bool(final_ev and final_ev.get("status") == "success")
            browser_manager.record_metric("requests_ok" if succeeded else "requests_failed")
        finally:
            await browser_manager.release_slot(
                slot,
                reset_in_background=not (thread_id and succeeded),
                keep_thread=bool(thread_id and succeeded),
            )

        if not final_ev or final_ev.get("status") != "success":
            st = (final_ev or {}).get("status")
            code = (final_ev or {}).get("code") or ("rate_limit_captcha" if st == "blocked" else "timeout")
            http_status = 429 if code == "rate_limit_captcha" else (503 if code == "consent_required" else 504)
            err_type = "rate_limit_error" if http_status == 429 else "server_error"
            return _openai_error(
                (final_ev or {}).get("message") or f"Response timed out after {settings.max_wait}s.",
                http_status,
                err_type,
                code,
            )

        text = final_ev.get("full_text") or ""
        if stop_sequences:
            text, _stopped = apply_stop_sequences(text, stop_sequences)

        tool_calls: list[dict] = []
        if tools_block:
            text, tool_calls = parse_tool_calls(text, allowed_tool_names)

        if json_mode and not tool_calls:
            ok_json, normalized, json_err = validate_json_response(text, response_format)
            if ok_json:
                text = normalized
            else:
                # One in-thread repair turn when the first response wasn't valid JSON.
                repair_slot, repair_err = await browser_manager.prepare_slot_and_submit(
                    f"Your previous reply was not valid JSON ({json_err}). "
                    "Return ONLY valid JSON matching the requested format, with no fences or extra text.",
                    force_new=False,
                    thread_id=thread_id,
                    latest_query=(
                        f"Your previous reply was not valid JSON ({json_err}). "
                        "Return ONLY valid JSON matching the requested format, with no fences or extra text."
                    ),
                    model=target_model,
                ) if thread_id else (None, "no_thread")
                if repair_slot is not None and not repair_err:
                    rep_ev = None
                    try:
                        async for ev in stream_slot_events(repair_slot):
                            rep_ev = ev
                    finally:
                        rep_ok = bool(rep_ev and rep_ev.get("status") == "success")
                        await browser_manager.release_slot(
                            repair_slot,
                            reset_in_background=not (thread_id and rep_ok),
                            keep_thread=bool(thread_id and rep_ok),
                        )
                    if rep_ev and rep_ev.get("status") == "success":
                        rep_ok_json, rep_norm, _ = validate_json_response(
                            rep_ev.get("full_text") or "", response_format
                        )
                        if rep_ok_json:
                            text = rep_norm

        if tool_calls:
            finish = "tool_calls"
            message: dict = {
                "role": "assistant",
                "content": text or None,
                "tool_calls": tool_calls,
                "refusal": None,
            }
        else:
            finish = "length" if final_ev.get("mode") == "stream_timeout_partial" else "stop"
            message = {"role": "assistant", "content": text, "refusal": None}

        return {
            "id": completion_id,
            "object": "chat.completion",
            "created": created,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": message,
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
        sent_tool_buffer = ""
        finish = "stop"
        errored = False
        completed = False
        cancelled = False
        web_fallback_tried = False
        try:
            yield make_sse([{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None, "logprobs": None}])
            for attempt in range(3):
                retry_needed = False
                buffered = ""
                sent_tool_buffer = ""
                async for ev in stream_slot_events(slot, is_disconnected=request.is_disconnected):
                    if ev.get("status") == "cancelled":
                        cancelled = True
                        break
                    full = ev.get("full_text") or ""
                    if not sent and full and _NO_RESPONSE_MSG.startswith(full.strip()):
                        buffered = full
                        if ev.get("done") and attempt < 2 and await _retry_no_response_if_needed(slot):
                            retry_needed = True
                            break
                        if not ev.get("done"):
                            continue
                    if (
                        not sent
                        and not web_fallback_tried
                        and settings.auto_followup_on_web_fallback
                        and full
                        and _might_be_web_results_fallback(full)
                    ):
                        buffered = full
                        if ev.get("done") and _is_web_results_fallback(full) and await _retry_web_fallback_if_needed(slot):
                            web_fallback_tried = True
                            retry_needed = True
                            break
                        if not ev.get("done"):
                            continue
                    if len(full) > len(sent) and full.startswith(sent):
                        candidate = full
                        stopped = False
                        if stop_sequences:
                            candidate, stopped = apply_stop_sequences(candidate, stop_sequences)
                        if tools_block and "<tool_call>" in candidate.lower():
                            sent_tool_buffer = candidate
                            if not ev.get("done") and not stopped:
                                continue
                        elif len(candidate) > len(sent):
                            emit_upto = len(candidate)
                            if tools_block and not ev.get("done") and not stopped:
                                hold = _partial_tag_prefix_len(candidate)
                                if hold:
                                    emit_upto = max(len(sent), len(candidate) - hold)
                            if emit_upto > len(sent):
                                piece = candidate[len(sent):emit_upto]
                                sent = candidate[:emit_upto]
                                yield make_sse([{"index": 0, "delta": {"content": piece}, "finish_reason": None, "logprobs": None}])
                        if stopped:
                            completed = True
                            finish = "stop"
                            await browser_manager.click_stop_if_visible(slot.page)
                            break
                    if ev.get("done"):
                        if ev.get("status") != "success":
                            errored = True
                            err_status = ev.get("status")
                            err_code = ev.get("code") or ("rate_limit_captcha" if err_status == "blocked" else "timeout")
                            err_type = "rate_limit_error" if err_code == "rate_limit_captcha" else "server_error"
                            err_body = {
                                "error": {
                                    "message": ev.get("message") or f"Response timed out after {settings.max_wait}s.",
                                    "type": err_type,
                                    "code": err_code,
                                }
                            }
                            yield f"data: {json.dumps(err_body)}\n\n"
                        elif attempt < 2 and _is_no_response_fallback(full) and await _retry_no_response_if_needed(slot):
                            sent = ""
                            sent_tool_buffer = ""
                            retry_needed = True
                        else:
                            completed = True
                            if ev.get("mode") == "stream_timeout_partial":
                                finish = "length"
                        break
                if cancelled:
                    break
                if retry_needed:
                    continue
                if buffered and not sent and not sent_tool_buffer and not errored:
                    sent = buffered
                    yield make_sse([{"index": 0, "delta": {"content": buffered}, "finish_reason": None, "logprobs": None}])
                break

            if cancelled:
                await browser_manager.click_stop_if_visible(slot.page)
                browser_manager.record_metric("requests_failed")
                return
            if not errored:
                if sent_tool_buffer:
                    cleaned_text, parsed_calls = parse_tool_calls(sent_tool_buffer, allowed_tool_names)
                    if parsed_calls:
                        if len(cleaned_text) > len(sent) and cleaned_text.startswith(sent):
                            yield make_sse([{"index": 0, "delta": {"content": cleaned_text[len(sent):]}, "finish_reason": None, "logprobs": None}])
                            sent = cleaned_text
                        delta_calls = [{"index": i, **tc} for i, tc in enumerate(parsed_calls)]
                        yield make_sse([{"index": 0, "delta": {"tool_calls": delta_calls}, "finish_reason": None, "logprobs": None}])
                        finish = "tool_calls"
                    elif len(sent_tool_buffer) > len(sent) and sent_tool_buffer.startswith(sent):
                        yield make_sse([{"index": 0, "delta": {"content": sent_tool_buffer[len(sent):]}, "finish_reason": None, "logprobs": None}])
                        sent = sent_tool_buffer
                browser_manager.record_metric("requests_ok")
                yield make_sse([{"index": 0, "delta": {}, "finish_reason": finish, "logprobs": None}])
                if include_usage:
                    yield make_sse([], usage=_usage(prompt, sent))
            else:
                browser_manager.record_metric("requests_failed")
            yield "data: [DONE]\n\n"
        except asyncio.CancelledError:
            cancelled = True
            await browser_manager.click_stop_if_visible(slot.page)
            browser_manager.record_metric("requests_failed")
            raise
        finally:
            keep = bool(thread_id and completed and not errored and not cancelled)
            await browser_manager.release_slot(
                slot,
                reset_in_background=not keep,
                keep_thread=keep,
            )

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
        browser_manager.record_metric("requests_failed")
        return JSONResponse(status_code=504, content=final_ev or {"status": "timeout"})
    browser_manager.record_metric("requests_ok")
    return {"status": "success", "model": settings.target_model_name, "answer": final_ev.get("full_text", "")}
