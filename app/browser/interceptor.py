"""Push-based `/async/folif` stream interceptor and selectolax HTML parser."""

from __future__ import annotations

import asyncio
import re
import time
import urllib.parse
from typing import TYPE_CHECKING, AsyncIterator

from selectolax.lexbor import LexborHTMLParser, LexborNode

from app.browser import selectors as S
from app.browser.diagnostics import capture_failure_snapshot
from app.config import settings

if TYPE_CHECKING:
    from app.browser.manager import PageSlot

INTERCEPTOR_JS = r"""
(() => {
    if (window.__folifHookInstalled) return;
    window.__folifHookInstalled = true;

    const extractUrl = (input) => {
        if (typeof input === "string") return input;
        if (input && typeof input.url === "string") return input.url;
        if (input && typeof input.href === "string") return input.href;
        return "";
    };
    const isFolif = (u) => typeof u === "string" && u.includes("/async/folif");
    const emit = (payload) => {
        try {
            if (typeof window.__proxyFolifEvent === "function") {
                const tagged = (payload && typeof payload === "object" && payload.epoch === undefined)
                    ? { ...payload, epoch: window.__proxyReqEpoch || 0 }
                    : payload;
                window.__proxyFolifEvent(tagged);
            }
        } catch (e) {}
    };

    const origFetch = window.fetch;
    window.fetch = async function(input, init) {
        const url = extractUrl(input);
        const match = isFolif(url) && (!init || !init.__fromProxy);
        const epoch = window.__proxyReqEpoch || 0;
        if (match) emit({ type: "start", url, epoch });
        try {
            const response = await origFetch.apply(this, arguments);
            if (match) {
                const cloned = response.clone();
                if (cloned.body && cloned.body.getReader) {
                    (async () => {
                        const reader = cloned.body.getReader();
                        const decoder = new TextDecoder();
                        try {
                            while (true) {
                                const { done, value } = await reader.read();
                                if (done) break;
                                const chunk = decoder.decode(value, { stream: true });
                                if (chunk) emit({ type: "chunk", chunk, epoch });
                            }
                            const tail = decoder.decode();
                            if (tail) emit({ type: "chunk", chunk: tail, epoch });
                        } catch (e) {
                        } finally {
                            emit({ type: "end", epoch });
                        }
                    })();
                } else {
                    cloned.text()
                        .then((text) => { if (text) emit({ type: "chunk", chunk: text, epoch }); })
                        .catch(() => {})
                        .finally(() => emit({ type: "end", epoch }));
                }
            }
            return response;
        } catch (err) {
            if (match) emit({ type: "end", epoch });
            throw err;
        }
    };

    const origOpen = XMLHttpRequest.prototype.open;
    XMLHttpRequest.prototype.open = function(method, url) {
        try {
            const urlStr = extractUrl(url);
            if (isFolif(urlStr)) {
                let lastLen = 0;
                const epoch = window.__proxyReqEpoch || 0;
                this.addEventListener("loadstart", () => {
                    lastLen = 0;
                    emit({ type: "start", url: urlStr, epoch });
                });
                const drain = () => {
                    try {
                        const fullText = this.responseText || "";
                        if (fullText.length > lastLen) {
                            const chunk = fullText.slice(lastLen);
                            lastLen = fullText.length;
                            emit({ type: "chunk", chunk, epoch });
                        }
                    } catch (e) {}
                };
                this.addEventListener("progress", drain);
                this.addEventListener("readystatechange", () => {
                    if (this.readyState === 3 || this.readyState === 4) drain();
                    if (this.readyState === 4) emit({ type: "end", epoch });
                });
                this.addEventListener("error", () => emit({ type: "end", epoch }));
                this.addEventListener("abort", () => emit({ type: "end", epoch }));
                this.addEventListener("timeout", () => emit({ type: "end", epoch }));
            }
        } catch (e) {}
        return origOpen.apply(this, arguments);
    };
})();
"""

SEND_CHAT_MESSAGE_JS = r"""
async (message) => {
    const sleep = (ms) => new Promise(r => setTimeout(r, ms));
    const isVisible = (el) => {
        if (!el || !el.isConnected) return false;
        const rect = el.getBoundingClientRect();
        return rect.width > 10 && rect.height > 10 && el.offsetParent !== null;
    };
    const findInputBox = () => {
        const els = Array.from(document.querySelectorAll(
            ".ITIRGe, textarea, [role='textbox'], div[contenteditable='true']"
        )).filter(isVisible);
        return els.length ? els[els.length - 1] : null;
    };
    const findSendButton = () => {
        const btns = Array.from(document.querySelectorAll(
            ".uMMzHc.OEueve, button[aria-label*='Send'], button[aria-label*='Submit']"
        )).filter(el => el && el.isConnected && el.offsetParent !== null && !el.disabled);
        return btns.length ? btns[btns.length - 1] : null;
    };

    try {
        for (const s of [
            "button[aria-label*='Close']",
            "button[aria-label*='Dismiss']",
            "button[aria-label*='Stay signed out']",
            "div[role='dialog'] button"
        ]) {
            const b = document.querySelector(s);
            if (b && b.offsetParent !== null) { b.click(); break; }
        }

        let box = findInputBox();
        if (!box) return { ok: false, reason: "no_input_box" };

        box.scrollIntoView({ block: "center" });
        box.click();
        box.focus();
        await sleep(70);

        box = findInputBox() || document.activeElement;
        if (!box) return { ok: false, reason: "lost_input_box" };
        box.focus();

        let inserted = false;
        try {
            document.execCommand("selectAll", false, null);
            inserted = document.execCommand("insertText", false, message);
        } catch (e) { inserted = false; }

        const currentVal = ((box.value !== undefined ? box.value : box.innerText) || "").trim();
        if (!inserted || !currentVal) {
            if ("value" in box) {
                const proto = box.tagName === "TEXTAREA"
                    ? window.HTMLTextAreaElement.prototype
                    : window.HTMLInputElement.prototype;
                const nativeSetter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
                if (nativeSetter) nativeSetter.call(box, message);
                else box.value = message;
            } else {
                box.textContent = message;
            }
        }

        box.dispatchEvent(new InputEvent("input", { bubbles: true, data: message, inputType: "insertText" }));
        box.dispatchEvent(new Event("change", { bubbles: true }));
        await sleep(140);

        const boxValue = (b) => b ? ((b.value !== undefined ? b.value : b.innerText) || "").trim() : "";
        const isCleared = () => {
            const b = findInputBox();
            return !b || boxValue(b) !== message.trim();
        };

        const rawBox = findInputBox();
        if (rawBox && (rawBox.disabled || rawBox.readOnly || rawBox.getAttribute("aria-disabled") === "true")) {
            return { ok: false, reason: "input_disabled", sent: false, url: location.href };
        }

        // Hydration gate: the send button only becomes enabled once React has
        // processed the input events above. Pressing Enter before that is a
        // no-op and the box never clears (the classic intermittent failure).
        const rawSendButton = () => {
            const btns = Array.from(document.querySelectorAll(
                ".uMMzHc.OEueve, button[aria-label*='Send'], button[aria-label*='Submit']"
            )).filter(el => el && el.isConnected && el.offsetParent !== null);
            return btns.length ? btns[btns.length - 1] : null;
        };
        const waitSendReady = async (ms) => {
            const deadline = Date.now() + ms;
            while (Date.now() < deadline) {
                const btn = rawSendButton();
                if (!btn) return true;  // Enter-only UI variant: nothing to wait for.
                if (!btn.disabled) return true;
                await sleep(120);
            }
            const btn = rawSendButton();
            return !btn || !btn.disabled;
        };

        if (!await waitSendReady(1500)) {
            // Re-dispatch input in case the first events fired before hydration.
            const b = findInputBox();
            if (b) {
                b.dispatchEvent(new InputEvent("input", { bubbles: true, data: message, inputType: "insertText" }));
                b.dispatchEvent(new Event("change", { bubbles: true }));
            }
            if (!await waitSendReady(1500)) {
                return { ok: false, reason: "send_button_disabled", sent: false, url: location.href };
            }
        }

        const sendBtn = findSendButton();
        if (sendBtn) {
            sendBtn.click();
            for (let i = 0; i < 10; i++) {
                await sleep(120);
                if (isCleared()) return { ok: true, needsEnterKey: false, sent: true };
            }
        }

        const target = findInputBox() || document.activeElement;
        if (target && target.isConnected) {
            target.focus();
            const evInit = { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, cancelable: true };
            target.dispatchEvent(new KeyboardEvent("keydown", evInit));
            target.dispatchEvent(new KeyboardEvent("keypress", evInit));
            target.dispatchEvent(new KeyboardEvent("keyup", evInit));
        }
        for (let i = 0; i < 10; i++) {
            await sleep(150);
            if (isCleared()) return { ok: true, needsEnterKey: true, sent: true };
        }
        return {
            ok: false,
            reason: "send_not_confirmed",
            needsEnterKey: true,
            url: location.href,
            boxValue: boxValue(findInputBox()),
        };
    } catch (err) {
        return { ok: false, error: err.toString() };
    }
}
"""

_NOISE_SELECTOR = S.NOISE_SELECTOR
_BLOCK_SELECTOR = S.BLOCK_SELECTOR
_ATTACHMENT_BANNER_RE = re.compile(r"^\s*You sent:[^\n]*(?:\n|$)", re.IGNORECASE)
_THINKING_PLACEHOLDERS = {
    "thinking",
    "thinking...",
    "searching",
    "searching...",
    "searching the web",
    "searching the web...",
    "generating",
    "generating...",
    "looking up",
    "one moment",
    "one moment...",
    "just a moment",
    "just a moment...",
}
_UI_CHROME_RE = re.compile(
    r"^(?:shared\s+\d+\s+files?(?:\s*show\s+(?:all|less))*|(?:show\s+(?:all|less)\s*)+)$",
    re.IGNORECASE,
)


def strip_attachment_banner(text: str) -> str:
    """Removes Google's screen-reader prefix from turns that include attachments."""
    if not text:
        return text
    return _ATTACHMENT_BANNER_RE.sub("", text, count=1).strip()


def is_thinking_placeholder(text: str) -> bool:
    """Returns True when text is only a transient Google AI loading label or UI chrome."""
    cleaned = re.sub(r"\s+", " ", text.strip()).lower()
    return not cleaned or cleaned in _THINKING_PLACEHOLDERS or bool(_UI_CHROME_RE.match(cleaned))


_BLOCK_TAGS = {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "tr", "li"}


def _clean_ws(text: str) -> str:
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _normalize_math_nodes(root: LexborNode) -> None:
    """Replaces Google AI Mode / KaTeX math widgets with raw LaTeX delimiters."""
    for math_root in root.css("[data-xpm-copy-root]"):
        latex = math_root.attributes.get("data-xpm-latex")
        if not latex:
            inner = math_root.css_first("[data-xpm-latex]")
            if inner is not None:
                latex = inner.attributes.get("data-xpm-latex")
        if latex:
            latex = latex.strip()
            is_block = math_root.attributes.get("data-xpm-math-type") == "block"
            math_root.replace_with(f"\n\n$${latex}$$\n\n" if is_block else f"${latex}$")

    for katex in root.css(".katex"):
        ann = katex.css_first("annotation[encoding='application/x-tex']")
        if ann is not None:
            latex = ann.text(separator="").strip()
            if latex:
                parent = katex.parent
                is_block = parent is not None and "katex-display" in (
                    parent.attributes.get("class") or ""
                )
                katex.replace_with(f"\n\n$${latex}$$\n\n" if is_block else f"${latex}$")

    # Strip any remaining MathML screen-reader annotations so they don't leak prose.
    for ann in root.css("math annotation[encoding='text/plain']"):
        ann.decompose()


def _normalize_link_href(raw_href: str) -> str:
    """Resolves Google redirect URLs (`/url?q=...`) and keeps valid http(s) links."""
    href = (raw_href or "").strip()
    if not href:
        return ""
    if href.startswith("/url?") or href.startswith("https://www.google.com/url?"):
        parsed = urllib.parse.urlparse(href)
        qs = urllib.parse.parse_qs(parsed.query)
        target = (qs.get("q") or qs.get("url") or [""])[0].strip()
        if target:
            href = target
    parsed = urllib.parse.urlparse(href)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return href
    return ""


def _is_inline_div(node: LexborNode) -> bool:
    """Google wraps inline entity chips in `<div style='display: contents'>` / `<div class='AzjvZe'>`."""
    style = (node.attributes.get("style") or "").replace(" ", "").lower()
    if "display:contents" in style or "display:inline" in style:
        return True
    cls = node.attributes.get("class") or ""
    return "AzjvZe" in cls


def _collect_inline_aware_text(node: LexborNode) -> str:
    """Extracts text preserving inline continuity, links, and block breaks."""
    out: list[str] = []

    def _walk(cur: LexborNode) -> None:
        tag = (cur.tag or "").lower()
        if tag == "-text":
            out.append(cur.text(separator=""))
            return
        if tag == "br":
            out.append("\n")
            return
        if tag == "a":
            href = _normalize_link_href(cur.attributes.get("href") or "")
            inner_buf: list[str] = []
            child = cur.child
            while child is not None:
                txt = _collect_inline_aware_text(child)
                if txt:
                    inner_buf.append(txt)
                child = child.next
            label = re.sub(r"\s+", " ", "".join(inner_buf)).strip()
            if href:
                if not label or label == href or href in label:
                    out.append(label or href)
                else:
                    out.append(f"[{label}]({href})")
            elif label:
                out.append(label)
            return
        if tag == "td" or tag == "th":
            child = cur.child
            while child is not None:
                _walk(child)
                child = child.next
            out.append("\t")
            return

        is_block = tag in _BLOCK_TAGS and not (tag == "div" and _is_inline_div(cur))
        if is_block and out and not out[-1].endswith("\n"):
            out.append("\n")

        child = cur.child
        while child is not None:
            _walk(child)
            child = child.next

        if is_block and out and not out[-1].endswith("\n"):
            out.append("\n")

    _walk(node)
    return "".join(out)


def _extract_pre_code(block: LexborNode) -> str:
    """Extracts a `<pre>` code block without splitting syntax-highlight spans."""
    for br in block.css("br"):
        br.replace_with("\n")
    raw_code = block.text(separator="").replace("\r\n", "\n").strip("\n")
    if not raw_code.strip():
        return ""

    lang = ""
    parent = block.parent
    while parent is not None:
        if S.CODE_WRAPPER_CLASS in (parent.attributes.get("class") or ""):
            lbl = parent.css_first(S.CODE_LANG_SELECTOR)
            if lbl is not None:
                lang = lbl.text(separator="").strip().lower()
            break
        parent = parent.parent

    return f"```{lang}\n{raw_code}\n```"


def _extract_node_text(root: LexborNode) -> str:
    for noise in root.css(_NOISE_SELECTOR):
        noise.decompose()
    _normalize_math_nodes(root)

    raw_blocks = root.css(_BLOCK_SELECTOR)
    if raw_blocks:
        parts: list[str] = []
        seen_ids: set[int] = set()
        for block in raw_blocks:
            # Skip nested blocks whose ancestor is already in raw_blocks
            parent = block.parent
            nested = False
            while parent is not None:
                if parent.mem_id in seen_ids:
                    nested = True
                    break
                parent = parent.parent
            if nested:
                continue
            seen_ids.add(block.mem_id)

            tag = (block.tag or "").lower()
            cls = block.attributes.get("class") or ""
            if tag == "pre":
                fenced = _extract_pre_code(block)
                if fenced:
                    parts.append(fenced)
            elif S.CODE_WRAPPER_CLASS in cls:
                inner_pre = block.css_first("pre")
                if inner_pre is not None:
                    fenced = _extract_pre_code(inner_pre)
                    if fenced:
                        parts.append(fenced)
            elif "ZLzG0d" in cls:
                txt = _clean_ws(_collect_inline_aware_text(block))
                if txt:
                    parts.append(f"## {txt}")
            elif tag == "ol":
                items = [
                    f"{idx}. {_clean_ws(_collect_inline_aware_text(li))}"
                    for idx, li in enumerate(block.css("li"), 1)
                ]
                items = [it for it in items if not re.match(r"^\d+\.\s*$", it)]
                if items:
                    parts.append("\n".join(items))
            elif tag == "ul":
                items = [
                    f"• {_clean_ws(_collect_inline_aware_text(li))}"
                    for li in block.css("li")
                ]
                items = [it for it in items if it.strip("• \t\xa0\n")]
                if items:
                    parts.append("\n".join(items))
            else:
                txt = _clean_ws(_collect_inline_aware_text(block))
                if txt:
                    parts.append(txt)
        if parts:
            return "\n\n".join(parts).strip()

    return _clean_ws(_collect_inline_aware_text(root))


def _strip_noise_markers(text: str) -> str:
    """Removes Google screen-reader markers without corrupting code indentation or prose spaces."""
    text = re.sub(r"\s*Go to product viewer dialog for this item\.?\s*", "", text, flags=re.IGNORECASE)
    # Strip Highlight markers inside JSON quotes without leaving stray padding,
    # while keeping normal spaces between surrounding prose words (and never collapsing code indentation).
    text = re.sub(r'"[ \t]*\[Highlight\s+(?:start|end)\][ \t]*', '"', text, flags=re.IGNORECASE)
    text = re.sub(r'[ \t]*\[Highlight\s+(?:start|end)\][ \t]*"', '"', text, flags=re.IGNORECASE)
    text = re.sub(r"\[Highlight\s+(?:start|end)\]", "", text, flags=re.IGNORECASE)
    return text.strip()


_ECHO_NOISE_LINE_RE = re.compile(
    r"^(?:shared|\d+\s+files?|show\s+(?:all|less)|copied|copy|edit)$", re.IGNORECASE
)
_TRAILING_SHARED_RE = re.compile(r"(?:\n|^)Shared\s*\n\d+\s+files?(?:\s*\nShow\s+(?:all|less))*\s*$", re.IGNORECASE)


def _is_echoed_prompt(candidate: str, submitted_query: str) -> bool:
    """Returns True when extracted text is only an echo of the user's submitted prompt (plus file chrome)."""
    lines = [
        re.sub(r"\s+", " ", ln.strip())
        for ln in (candidate or "").splitlines()
        if ln.strip() and not _ECHO_NOISE_LINE_RE.match(ln.strip())
    ]
    cand = " ".join(lines).strip()
    query = re.sub(r"\s+", " ", (submitted_query or "").strip())
    if not cand or not query:
        return False
    if cand == query:
        return True
    # Only treat a prefix as an echo when it's substantial (e.g. truncated long prompt),
    # never a short answer like "pong" that happens to appear inside "Say pong. Nothing else.".
    return len(cand) >= 40 and len(cand) >= len(query) * 0.8 and query.startswith(cand)


def extract_folif_text(raw_html: str) -> tuple[str, str]:
    """Parses accumulated `/async/folif` HTML into `(short_answer, full_response)`."""
    if not raw_html:
        return "", ""

    clean_html = re.sub(r"^\)\]\}'\s*", "", raw_html)
    tree = LexborHTMLParser(clean_html)
    body = tree.body or tree.root
    if body is None:
        return "", ""

    aimfl_blocks = [
        el.text(separator="\n").strip()
        for el in body.css(S.SHORT_ANSWER)
        if el.text(separator="\n").strip()
    ]
    short_answer = aimfl_blocks[-1] if aimfl_blocks else ""

    roots = body.css(S.TARGET_ANSWER) or [body]
    full_parts = [part for r in roots if (part := _extract_node_text(r))]
    full_text = "\n\n".join(full_parts).strip()

    if not full_text and short_answer:
        full_text = short_answer
    if not short_answer and full_text:
        short_answer = full_text

    short_answer = _strip_noise_markers(_TRAILING_SHARED_RE.sub("", strip_attachment_banner(short_answer)))
    full_text = _strip_noise_markers(_TRAILING_SHARED_RE.sub("", strip_attachment_banner(full_text)))
    if is_thinking_placeholder(full_text):
        return "", ""
    return short_answer, full_text


async def _scrape_dom_fallback(page, min_turn_index: int = 0) -> tuple[str, bool, bool]:
    """Fallback DOM scrape returning `(full_text, dom_complete, stop_visible)`."""
    try:
        res = await page.evaluate(
            """(minTurnIndex) => {
                const stopVisible = Array.from(document.querySelectorAll(
                    "button[aria-label*='Stop'], [role='button'][aria-label*='Stop']"
                )).some(el => el && el.offsetParent !== null);
                let containers = Array.from(document.querySelectorAll("[data-scope-id='turn']"));
                if (!containers.length) containers = Array.from(document.querySelectorAll("[data-subtree='aimc']"));
                const perTurn = containers.length > 0;
                // [data-container-id='main-col'] is one outer column for the whole
                // chat, not one box per turn — never index it by turn.
                if (!perTurn) containers = Array.from(document.querySelectorAll("[data-container-id='main-col']"));
                if (!containers.length) return { html: "", complete: false, stopVisible };
                if (perTurn && containers.length <= minTurnIndex) return { html: "", complete: false, stopVisible };
                const latest = containers[containers.length - 1];
                const root = latest.closest("[data-scope-id='turn'], [data-subtree='aimc']") || latest.parentElement || latest;
                const t5 = latest.querySelector("[data-target-container-id='5']") || root.querySelector("[data-target-container-id='5']") || (minTurnIndex === 0 ? document.querySelector("[data-target-container-id='5']") : null);
                const btns = Array.from(root.querySelectorAll(
                    "button[aria-label='Copy text'], button[aria-label='Good response'], button[aria-label='Bad response']"
                ));
                const enabled = btns.length > 0 && btns.every(
                    b => !b.disabled && !b.hasAttribute("disabled") && b.getAttribute("aria-disabled") !== "true"
                );
                const blocks = Array.from(
                    latest.querySelectorAll(
                        ".ZLzG0d, .n6owBd.awi2gc, .AHmQrc, .cPGBZb.anpM1c, ul.XSq4R, ol.XSq4R, table, .rq1a2, pre"
                    )
                );
                // Prefer t5, then isolated answer blocks (excludes user-prompt header like "Copied/Copy/Edit"),
                // and only fall back to the raw turn once completion buttons are enabled.
                if (t5) {
                    return { html: t5.outerHTML || "", complete: enabled && !stopVisible, stopVisible };
                }
                if (blocks.length > 0) {
                    const topBlocks = blocks.filter(b => !blocks.some(o => o !== b && o.contains(b)));
                    return { html: topBlocks.map(b => b.outerHTML || "").join(""), complete: enabled && !stopVisible, stopVisible };
                }
                if (enabled && !stopVisible) {
                    return { html: latest.outerHTML || "", complete: true, stopVisible: false };
                }
                return { html: "", complete: false, stopVisible };
            }""",
            min_turn_index,
        )
        if not res or not isinstance(res, dict):
            return "", False, False
        stop_visible = bool(res.get("stopVisible", False))
        if not res.get("html"):
            return "", False, stop_visible
        _, full_text = extract_folif_text(res["html"])
        return full_text, bool(res.get("complete", False)), stop_visible
    except Exception:
        return "", False, False


async def _detect_live_block(page) -> tuple[str, str] | None:
    """Fast mid-stream check for Google CAPTCHA / consent interstitials."""
    try:
        info = await page.evaluate(
            """() => {
                const text = (document.body ? document.body.innerText.slice(0, 2000) : "").toLowerCase();
                const captcha = !!document.querySelector(
                    "iframe[src*='recaptcha'], iframe[src*='captcha'], form#captcha-form, textarea#g-recaptcha-response"
                );
                return { text, captcha, url: location.href };
            }"""
        )
    except Exception:
        return None
    if not isinstance(info, dict):
        return None
    text = info.get("text") or ""
    url = info.get("url") or ""
    if info.get("captcha") or "unusual traffic" in text:
        return ("rate_limit_captcha", "Google is showing a CAPTCHA/unusual-traffic challenge.")
    if "before you continue" in text or "consent.google.com" in url:
        return ("consent_required", "Google is showing a consent page; accept it once in the browser profile.")
    return None


async def stream_slot_events(
    slot: PageSlot,
    is_disconnected=None,
) -> AsyncIterator[dict]:
    """Consumes pushed `/async/folif` events from `slot.queue` with a DOM fallback."""
    start = time.monotonic()
    raw_buffer: list[str] = []
    active_streams = 0
    stream_completed_once = False
    emitted_full = ""
    last_change_time = time.monotonic()
    last_parse_time = 0.0
    buffer_dirty = False
    has_received_content = False
    dom_complete = False
    last_dom_poll = 0.0
    dom_poll_interval = 0.12
    saw_folif_event = False
    checked_live_block = False

    raw_query = getattr(slot, "last_submitted_query", "")
    last_query = raw_query if isinstance(raw_query, str) else ""
    raw_epoch = getattr(slot, "event_epoch", None)
    expected_epoch = raw_epoch if isinstance(raw_epoch, int) else None
    parse_min_interval = max(0.0, float(settings.parse_min_interval))

    def _flush_buffer() -> dict | None:
        nonlocal last_parse_time, buffer_dirty, has_received_content, emitted_full
        if not buffer_dirty or not raw_buffer:
            return None
        buffer_dirty = False
        last_parse_time = time.monotonic()
        _, full_text = extract_folif_text("".join(raw_buffer))
        if full_text and _is_echoed_prompt(full_text, last_query):
            full_text = ""
        if not full_text or full_text == emitted_full:
            return None
        if emitted_full and not full_text.startswith(emitted_full):
            # Ignore non-prefix rewrites while streaming to avoid splicing garbled text.
            # If the new text is strictly longer and genuinely replaced a transient snippet
            # before completion, wait for final DOM/idle rather than duplicating output.
            return None
        has_received_content = True
        delta = full_text[len(emitted_full):]
        emitted_full = full_text
        if not delta:
            return None
        return {
            "status": "streaming",
            "delta": delta,
            "full_text": emitted_full,
            "done": False,
        }

    while True:
        if is_disconnected is not None:
            try:
                if await is_disconnected():
                    yield {
                        "status": "cancelled",
                        "message": "Client disconnected.",
                        "full_text": emitted_full,
                        "done": True,
                    }
                    return
            except Exception:
                pass

        elapsed = time.monotonic() - start
        remaining = settings.max_wait - elapsed
        if remaining <= 0:
            break

        grace = settings.post_complete_grace if (stream_completed_once or dom_complete) else settings.stable_for
        if buffer_dirty:
            wait_timeout = min(remaining, max(0.02, parse_min_interval - (time.monotonic() - last_parse_time)))
        elif not saw_folif_event and active_streams == 0:
            wait_timeout = min(remaining, dom_poll_interval)
        else:
            wait_timeout = min(remaining, grace if (has_received_content and active_streams == 0) else 0.15)

        force_parse = False
        try:
            event = await asyncio.wait_for(slot.queue.get(), timeout=max(0.02, wait_timeout))
            if not isinstance(event, dict):
                continue
            ev_epoch = event.get("epoch")
            if expected_epoch is not None and isinstance(ev_epoch, int) and ev_epoch != expected_epoch:
                continue
            etype = event.get("type")
            if etype == "start":
                saw_folif_event = True
                active_streams += 1
                last_change_time = time.monotonic()
            elif etype == "chunk":
                saw_folif_event = True
                chunk = event.get("chunk") or ""
                if chunk:
                    raw_buffer.append(chunk)
                    buffer_dirty = True
                    last_change_time = time.monotonic()
                    if (time.monotonic() - last_parse_time) >= parse_min_interval:
                        force_parse = True
            elif etype == "end":
                saw_folif_event = True
                active_streams = max(0, active_streams - 1)
                if active_streams == 0:
                    stream_completed_once = True
                last_change_time = time.monotonic()
                force_parse = True
        except asyncio.TimeoutError:
            if buffer_dirty:
                force_parse = True

        if force_parse or (buffer_dirty and (time.monotonic() - last_parse_time) >= parse_min_interval):
            parsed_ev = _flush_buffer()
            if parsed_ev is not None:
                yield parsed_ev

        now_mono = time.monotonic()
        # Poll live DOM immediately when no push /async/folif events have arrived
        # (Patchright runs add_init_script in an isolated world so main-world fetch hooks miss Google's stream).
        if not saw_folif_event and active_streams == 0 and (now_mono - last_dom_poll) >= dom_poll_interval:
            last_dom_poll = now_mono
            dom_text, dom_complete, stop_visible = await _scrape_dom_fallback(slot.page, slot.turn_counter)
            if dom_text and _is_echoed_prompt(dom_text, last_query):
                dom_text = ""
            if dom_text and dom_text != emitted_full:
                # Stream incremental suffix while Google appends cleanly.
                if not emitted_full or dom_text.startswith(emitted_full):
                    has_received_content = True
                    delta = dom_text[len(emitted_full):]
                    emitted_full = dom_text
                    last_change_time = now_mono
                    if delta:
                        yield {
                            "status": "streaming",
                            "delta": delta,
                            "full_text": emitted_full,
                            "done": False,
                        }
                elif dom_complete and not stop_visible and len(dom_text) > len(emitted_full):
                    # On DOM completion, recover full text if Google reformatted an earlier snippet
                    # (e.g. inline entity link or equation swap) and broke strict startswith().
                    has_received_content = True
                    emitted_full = dom_text
                    last_change_time = now_mono
            # Fast-finish immediately once Google enables Copy/Good/Bad response buttons.
            if has_received_content and dom_complete and not stop_visible:
                slot.turn_counter += 1
                yield {
                    "status": "success",
                    "delta": "",
                    "full_text": emitted_full,
                    "done": True,
                }
                return

        if not has_received_content and not checked_live_block and (time.monotonic() - start) >= 3.0 and active_streams == 0:
            checked_live_block = True
            block = await _detect_live_block(slot.page)
            if block is not None:
                code, msg = block
                yield {
                    "status": "blocked",
                    "code": code,
                    "message": msg,
                    "done": True,
                }
                return

        if not has_received_content and (time.monotonic() - start) >= 2.0 and active_streams == 0 and saw_folif_event:
            dom_text, dom_complete, _ = await _scrape_dom_fallback(slot.page, slot.turn_counter)
            if dom_text and _is_echoed_prompt(dom_text, last_query):
                dom_text = ""
            if dom_text and dom_text != emitted_full:
                if not emitted_full or dom_text.startswith(emitted_full):
                    has_received_content = True
                    delta = dom_text[len(emitted_full):]
                    emitted_full = dom_text
                    last_change_time = time.monotonic()
                    if delta:
                        yield {
                            "status": "streaming",
                            "delta": delta,
                            "full_text": emitted_full,
                            "done": False,
                        }
        idle = time.monotonic() - last_change_time
        if has_received_content and active_streams == 0:
            if stream_completed_once or dom_complete:
                required_idle = settings.post_complete_grace
            elif not saw_folif_event:
                # Google AI Mode pauses 2-3s between sections (tables/sub-searches) while
                # Copy/Good/Bad buttons stay absent/disabled and stopVisible stays false.
                required_idle = max(settings.stable_for * 3.5, 5.0)
            else:
                required_idle = settings.stable_for
            if idle >= required_idle:
                parsed_ev = _flush_buffer()
                if parsed_ev is not None:
                    yield parsed_ev
                    continue
                dom_text, dom_complete, stop_visible = await _scrape_dom_fallback(slot.page, slot.turn_counter)
                if dom_text and _is_echoed_prompt(dom_text, last_query):
                    dom_text = ""
                if (
                    dom_text
                    and len(dom_text) > len(emitted_full)
                    and (not emitted_full or dom_text.startswith(emitted_full))
                ):
                    delta = dom_text[len(emitted_full):]
                    emitted_full = dom_text
                    last_change_time = time.monotonic()
                    if delta:
                        yield {
                            "status": "streaming",
                            "delta": delta,
                            "full_text": emitted_full,
                            "done": False,
                        }
                    continue

                if stop_visible:
                    # Browser is still actively generating; reset idle and keep waiting.
                    last_change_time = time.monotonic()
                    continue

                if len(emitted_full.strip()) < 40 and not dom_complete and idle < required_idle * 2:
                    # Guard against mid-stream fragment truncation when DOM isn't confirmed complete.
                    continue

                slot.turn_counter += 1
                yield {
                    "status": "success",
                    "delta": "",
                    "full_text": emitted_full,
                    "done": True,
                }
                return

    if buffer_dirty:
        parsed_ev = _flush_buffer()
        if parsed_ev is not None:
            yield parsed_ev

    if emitted_full:
        slot.turn_counter += 1
        yield {
            "status": "success",
            "mode": "stream_timeout_partial",
            "delta": "",
            "full_text": emitted_full,
            "done": True,
        }
    else:
        diag: dict | str = {}
        try:
            diag = await slot.page.evaluate(
                """() => ({
                    title: document.title,
                    turns: document.querySelectorAll("[data-scope-id='turn']").length,
                    aimc: document.querySelectorAll("[data-subtree='aimc']").length,
                    mainCol: document.querySelectorAll("[data-container-id='main-col']").length,
                    t5: document.querySelectorAll("[data-target-container-id='5']").length,
                    body: (document.body?.innerText || "").replace(/\\s+/g, " ").trim().slice(0, 200),
                })"""
            )
        except Exception as exc:
            diag = f"eval_error: {exc}"
        print(
            f"[STREAM #{slot.slot_id}] Timeout after {settings.max_wait}s: "
            f"url={slot.page.url!r} folif_chunks={len(raw_buffer)} diag={diag}"
        )
        await capture_failure_snapshot(
            slot.page,
            "stream_timeout",
            slot_id=slot.slot_id,
            extra={"folif_chunks": len(raw_buffer), "diag": diag},
        )
        yield {
            "status": "not_found",
            "message": f"Response timed out after {settings.max_wait}s.",
            "done": True,
        }
