"""Fetch bounded HTTP text with interruptible I/O and HTML extraction."""
from __future__ import annotations
import codecs
import asyncio
import json
import logging
import re
import zlib
import httpx
from html.parser import HTMLParser
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

MAX_CHARS = 50_000
MAX_BODY_BYTES = 16 * 1024 * 1024
READ_CHUNK_BYTES = 64 * 1024
MAX_DECODED_BYTES = 16 * 1024 * 1024
_SKIP_TAGS = frozenset({"script", "style", "nav"})
_BLOCK_TAGS = frozenset({"address", "article", "aside", "blockquote", "div", "dl", "dt", "dd",
                         "section", "header", "footer", "h1", "h2", "h3", "h4", "h5", "h6",
                         "p", "pre", "ul", "ol", "li", "table", "tr", "hr", "br"})
_UA = "cognitive-agent"


def _request_bytes(url, timeout, *, method="GET", headers=None, data=None):
    """One total deadline through connection, headers and body; close on control exits.

    Used by fetch and JSON search transports. The synchronous tool worker owns
    its event loop, so checkpoint thread-local cancellation/deadlines remain
    visible while asynchronous socket I/O is in progress.
    """
    from core.checkpoint import pause_controller
    from core.session import get_task_context
    from core.task_runner import validate_timeout

    budget = validate_timeout(timeout)
    if budget is None:
        budget = 30

    async def request():
        async with httpx.AsyncClient(timeout=budget) as client:
            req = client.build_request(method, url, headers=headers, content=data)
            for redirect in range(client.max_redirects + 1):
                response = await client.send(req, stream=True, follow_redirects=False)
                try:
                    if response.has_redirect_location:
                        if redirect == client.max_redirects:
                            raise httpx.TooManyRedirects("Too many redirects", request=req)
                        req = response.next_request
                        continue  # close without draining an unbounded redirect body
                    response.raise_for_status()
                    parts, size = [], 0
                    async for chunk in response.aiter_raw(chunk_size=READ_CHUNK_BYTES):
                        room = MAX_BODY_BYTES + 1 - size
                        parts.append(chunk[:room])
                        size += min(len(chunk), room)
                        if size > MAX_BODY_BYTES:
                            break
                    raw = b"".join(parts)
                    return (response.status_code, response.headers, str(response.url),
                            raw[:MAX_BODY_BYTES], len(raw) > MAX_BODY_BYTES)
                finally:
                    await response.aclose()

    async def controlled():
        pause_controller.check(get_task_context()[1])
        # Includes client construction, redirects, response headers and body.
        async with asyncio.timeout(budget):
            pending = asyncio.create_task(request())
            try:
                while not pending.done():
                    await asyncio.wait({pending}, timeout=0.05)
                    pause_controller.check(get_task_context()[1])
                return await pending
            finally:
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

    try:
        return asyncio.run(controlled())
    except TimeoutError as exc:
        # Keep the runner's execution-domain deadline as a control exception.
        pause_controller.check(get_task_context()[1])
        raise httpx.ReadTimeout(f"Total request timed out ({budget}s)") from exc


def _decode_content(body, encoding, *, truncated=False):
    """Bound gzip/deflate expansion, including concatenated gzip members."""
    encoding = encoding.strip().lower()
    if not encoding or encoding == "identity":
        return body
    if encoding not in ("gzip", "x-gzip", "deflate"):
        raise ValueError(f"Unsupported content encoding: {encoding}")
    if not body:
        raise ValueError("Incomplete compressed response")
    parts, total = [], 0
    while body:
        decoder = zlib.decompressobj(31 if encoding in ("gzip", "x-gzip") else 15)
        piece = decoder.decompress(body, MAX_DECODED_BYTES + 1 - total)
        total += len(piece)
        if total > MAX_DECODED_BYTES or decoder.unconsumed_tail:
            raise ValueError(f"Decompressed body exceeds {MAX_DECODED_BYTES} bytes")
        parts.append(piece)
        if not decoder.eof and not truncated:
            raise ValueError("Incomplete compressed response")
        body = decoder.unused_data
        if body and encoding == "deflate":
            raise ValueError("Unexpected data after deflate response")
    return b"".join(parts)


class _HTMLTextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._skip = 0
        self._pre = 0
        self._parts: list[str] = []

    def _separator(self, value):
        if self._parts and not self._parts[-1].endswith(value):
            self._parts.append(value)

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            self._skip += 1
        if self._skip:
            return
        if tag in _BLOCK_TAGS:
            self._separator("\n")
        if tag in ("td", "th") and self._parts and not self._parts[-1].endswith("\n"):
            self._separator("\t")
        if tag == "pre":
            self._pre += 1

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS and self._skip > 0:
            self._skip -= 1
            return
        if self._skip:
            return
        if tag == "pre":
            self._pre = max(0, self._pre - 1)
        if tag in _BLOCK_TAGS:
            self._separator("\n")

    def handle_data(self, data):
        if self._skip == 0:
            self._parts.append(data if self._pre else re.sub(r"\s+", " ", data))

    def text(self) -> str:
        return "".join(self._parts).strip("\n")


def _extract_text(html: str) -> str:
    parser = _HTMLTextExtractor()
    parser.feed(html)
    parser.close()
    return parser.text()


def _header_get(headers, name: str) -> str:
    if headers is None:
        return ""
    getter = getattr(headers, "get", None)
    if callable(getter):
        val = getter(name) or getter(name.lower())
        if val:
            return val if isinstance(val, str) else str(val)
    if isinstance(headers, dict):
        for k, v in headers.items():
            if str(k).lower() == name.lower():
                return v if isinstance(v, str) else str(v)
    return ""


def _charset_from_content_type(content_type: str) -> str:
    match = re.search(r"\bcharset\s*=\s*[\"']?([^;\s\"']+)", content_type, re.IGNORECASE)
    return match.group(1) if match else "utf-8"


def _decode_body(body: bytes, content_type: str, *, truncated: bool = False) -> str:
    charset = _charset_from_content_type(content_type)
    for markers, encoding in (((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE), "utf-32"),
                              ((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE), "utf-16"),
                              ((codecs.BOM_UTF8,), "utf-8-sig")):
        if body.startswith(markers):
            charset = encoding
            break
    else:
        if _is_html(content_type) and not re.search(r"\bcharset\s*=", content_type, re.IGNORECASE):
            head = body[:4096].decode("ascii", errors="ignore")
            for meta in re.findall(r"<meta\b[^>]*>", head, re.IGNORECASE):
                match = re.search(r"\bcharset\s*=\s*[\"']?([\w.:-]+)", meta, re.IGNORECASE)
                if match:
                    charset = match.group(1)
                    break
    try:
        decoder = codecs.getincrementaldecoder(charset)
    except LookupError:
        decoder = codecs.getincrementaldecoder("utf-8")
    # A raw-byte cap can split the final code point; omit only that unfinished
    # suffix. Invalid bytes inside the available body still fail explicitly.
    return decoder(errors="strict").decode(body, final=not truncated)


def _is_html(content_type: str) -> bool:
    return "html" in content_type.lower()


def _is_text_or_json(content_type: str) -> bool:
    ct = content_type.lower()
    return ct.startswith("text/") or "json" in ct


def _handler(args=None, timeout=30):
    from core.tools.contracts import error_payload
    args = args or {}
    url = (args.get("url") or "").strip()
    if not url:
        return json.dumps({"error": "No url provided", "error_code": "invalid_argument"})
    offset = args.get("offset", 0)
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        return json.dumps({"error": "offset must be a non-negative integer", "error_code": "invalid_argument"})
    scheme = urlparse(url).scheme.lower()
    if scheme not in ("http", "https"):
        return json.dumps({"error": f"Unsupported URL scheme: {scheme or 'none'}", "error_code": "invalid_argument"})

    effective_timeout = args.get("timeout", timeout)
    from core.checkpoint import SuspendSignal
    try:
        status, headers, final_url, body, byte_limit_reached = _request_bytes(
            url, effective_timeout, headers={"User-Agent": _UA, "Accept-Encoding": "gzip, deflate"})
    except SuspendSignal:
        raise
    except httpx.HTTPStatusError as e:
        return json.dumps({"error": f"HTTP {e.response.status_code}", "error_code": "http_error"})
    except TimeoutError:
        raise
    except httpx.TimeoutException as exc:
        return json.dumps({"error": str(exc) or f"Request timed out ({effective_timeout}s)", "error_code": "timeout"})
    except Exception as e:
        return json.dumps(error_payload(e, default="network_error"))

    try:
        status_int = int(status) if status is not None else 0
    except (TypeError, ValueError):
        status_int = 0
    if status_int >= 400:
        return json.dumps({"error": f"HTTP {status_int}", "error_code": "http_error"})

    content_type = _header_get(headers, "Content-Type")
    if not _is_html(content_type) and not _is_text_or_json(content_type) and content_type:
        return json.dumps({"error": f"Unsupported content type: {content_type}", "error_code": "unsupported_type"})
    try:
        body = _decode_content(body, _header_get(headers, "Content-Encoding"),
                               truncated=byte_limit_reached)
        text = _decode_body(body, content_type, truncated=byte_limit_reached)
        signatures = (b"%PDF-", b"\x89PNG", b"GIF87a", b"GIF89a", b"\xff\xd8\xff", b"PK\x03\x04")
        if "\x00" in text or (not content_type and (body.startswith(signatures) or
                any(ord(ch) < 32 and ch not in "\t\n\r\f" for ch in text))):
            raise ValueError("Binary response cannot be returned as text")
    except (ValueError, LookupError, zlib.error) as exc:
        return json.dumps({"error": f"Cannot decode response text: {exc}", "error_code": "decode_error"})
    if _is_html(content_type):
        text = _extract_text(text)

    if offset > len(text):
        return json.dumps({
            "error": "offset exceeds the extracted text available within the body limit",
            "error_code": "invalid_argument",
            "available_chars": len(text),
            "byte_limit_reached": byte_limit_reached,
        })
    end = min(offset + MAX_CHARS, len(text))
    next_offset = end if end < len(text) else None
    notices = []
    if next_offset is not None:
        notices.append(f"【网页文本尚未读完】本段字符范围 [{offset}, {end})；"
                       f"如需后续，用 next_offset={next_offset} 作为下次 offset。"
                       "相同 offset 只会重复同一片段；每次请求重新抓取网页，内容可能变化。")
    if byte_limit_reached:
        notices.append("【已达到响应下载上限】仍可按 next_offset 读取已下载文本中的剩余片段；"
                       "next_offset=null 时已无可续读片段。下载上限外的内容不可用，"
                       "重复同一 URL/offset 不能突破上限，请改用更小的资源或具体页面。")

    return json.dumps({
        **({"notice": "".join(notices)} if notices else {}),
        "url": final_url,
        "status": status_int,
        "content_type": content_type,
        "text": text[offset:end],
        "offset": offset,
        "next_offset": next_offset,
        "byte_limit_reached": byte_limit_reached,
        "truncated": next_offset is not None or byte_limit_reached,
    }, ensure_ascii=False)


def register_web_fetch(registry):
    registry.register("web_fetch", {
        "type": "function",
        "function": {
            "name": "web_fetch",
            "description": (
                "Fetch up to 16 MiB from an HTTP/HTTPS URL and return extracted text, "
                "up to 50000 characters per call. Gzip/deflate expansion is limited to 16 MiB; "
                "oversized or invalid/binary text returns an error. HTML strips script/style/nav. "
                "Use next_offset as offset to read the next text segment; each call re-fetches the URL. "
                "Do not repeat the same offset expecting later text. "
                "byte_limit_reached means later raw bytes are unavailable; repeating the request "
                "cannot bypass that limit. "
                "No JS render, cookies, or PDF parsing."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "minLength": 1,
                        "description": "HTTP or HTTPS URL to fetch",
                    },
                    "offset": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "Zero-based character offset in extracted text (default 0); use next_offset for the following segment",
                    },
                    "timeout": {
                        "type": "number",
                        "description": "Positive total request timeout in seconds, including redirects, headers and body",
                    },
                    "sync": {
                        "type": "boolean",
                        "description": "true=blocking(default), false=fire-and-forget returns task_id",
                    },
                },
                "required": ["url"],
            },
        },
    }, _handler, toolset="core", validate_args=True)
