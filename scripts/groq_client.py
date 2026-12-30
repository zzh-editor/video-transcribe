"""Minimal Groq whisper-large-v3 HTTP client, credential resolver, and response normalizer.

Uses only Python 3.10+ stdlib.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import http.client
import json
import os
from pathlib import Path
import random
import re
import ssl
import sys
import time
from typing import Callable, Mapping, TextIO
import unicodedata
import urllib.parse
import urllib.request
import uuid

DEFAULT_GROQ_BASE = "https://api.groq.com"
DEFAULT_MODEL = "whisper-large-v3"
TRANSCRIPTIONS_PATH = "/openai/v1/audio/transcriptions"
STREAM_CHUNK_BYTES = 65536
SHORT_RETRY_MAX_S = 120.0
MAX_RETRIES = 3
MAX_TOTAL_WAIT_S = 180.0
DEFAULT_CJK_LANG_RATIO = 0.15

_GO_DUR_PART_RE = re.compile(r"(\d+(?:\.\d+)?)(ns|us|µs|μs|ms|s|m|h)")
_BODY_RETRY_RE = re.compile(
    r"try again in\s+([0-9]+(?:\.[0-9]+)?(?:h|m|s|ms)(?:[0-9]+(?:\.[0-9]+)?(?:m|s|ms))*)",
    re.IGNORECASE,
)
_ASCII_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]")
_QUOTA_EXHAUSTED_HINTS = (
    "per hour",
    "per day",
    "audio seconds",
    "audio-seconds",
    "daily limit",
    "hourly limit",
    "asph",
    "aspd",
    "quota exceeded",
    "insufficient_quota",
)

_LANG_NAME_TO_ISO = {
    "chinese": "zh",
    "mandarin": "zh",
    "english": "en",
    "japanese": "ja",
    "korean": "ko",
    "french": "fr",
    "german": "de",
    "spanish": "es",
    "russian": "ru",
    "italian": "it",
    "portuguese": "pt",
    "cantonese": "yue",
    "dutch": "nl",
    "polish": "pl",
    "turkish": "tr",
    "arabic": "ar",
    "hindi": "hi",
    "vietnamese": "vi",
    "thai": "th",
    "indonesian": "id",
    "malay": "ms",
    "swedish": "sv",
    "ukrainian": "uk",
}


class GroqClientError(RuntimeError):
    """Classified error from credential loading, transport, or Groq API responses."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status: int | None = None,
        retry_after_s: float | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.retry_after_s = retry_after_s
        self.headers = headers or {}


@dataclass
class NormalizedChunk:
    """Normalized Groq verbose_json response."""

    text: str
    language: str | None
    raw_language: str | None
    duration: float | None
    segments: list[dict] = field(default_factory=list)
    words: list[dict] = field(default_factory=list)
    x_groq_id: str | None = None
    ratelimit_headers: dict[str, str] = field(default_factory=dict)
    raw: dict = field(default_factory=dict)


def redact_secret(text: str, secret: str | None) -> str:
    """Strip any literal secret occurrences from diagnostic messages."""
    if not text:
        return ""
    cleaned = text
    if secret and len(secret) >= 4:
        cleaned = cleaned.replace(secret, "[REDACTED]")
    cleaned = re.sub(r"(?i)(authorization:\s*bearer\s+)\S+", r"\1[REDACTED]", cleaned)
    return cleaned


def default_config_paths(env: Mapping[str, str] | None = None) -> list[Path]:
    """Return ordered user-private config.json search paths for current OS."""
    environ = env if env is not None else os.environ
    paths: list[Path] = []
    if os.name == "nt":
        appdata = environ.get("APPDATA", "").strip()
        if appdata:
            paths.append(Path(appdata) / "video-transcribe" / "config.json")
        paths.append(Path.home() / ".config" / "video-transcribe" / "config.json")
    else:
        xdg = environ.get("XDG_CONFIG_HOME", "").strip()
        if xdg:
            paths.append(Path(xdg) / "video-transcribe" / "config.json")
        paths.append(Path.home() / ".config" / "video-transcribe" / "config.json")
    return paths


def resolve_credentials(
    *,
    env: Mapping[str, str] | None = None,
    config_paths: list[Path] | None = None,
    stderr: TextIO | None = None,
) -> tuple[str, str, str]:
    """Resolve (api_key, base_url, source_label) without validating any key prefix."""
    environ = env if env is not None else os.environ
    err_out = stderr if stderr is not None else sys.stderr
    base_override = environ.get("GROQ_API_BASE", "").strip()

    env_key = environ.get("GROQ_API_KEY", "").strip()
    if env_key:
        base_url = (base_override or DEFAULT_GROQ_BASE).rstrip("/")
        return env_key, base_url, "env:GROQ_API_KEY"

    candidates = config_paths if config_paths is not None else default_config_paths(environ)
    for cfg_path in candidates:
        if not cfg_path.is_file():
            continue
        if os.name != "nt":
            try:
                mode = cfg_path.stat().st_mode & 0o777
                if mode & 0o077 != 0:
                    print(
                        f"WARNING: {cfg_path} has overly permissive mode {oct(mode)}; "
                        f"run: chmod 600 '{cfg_path}'",
                        file=err_out,
                    )
            except OSError:
                pass
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise GroqClientError(
                "AUTH_ERROR",
                f"Failed to read config file {cfg_path}: {exc}",
            ) from exc
        if not isinstance(data, dict):
            raise GroqClientError("AUTH_ERROR", f"Invalid config.json format: {cfg_path}")
        api_key = str(data.get("api_key", "") or "").strip()
        if api_key:
            cfg_base = str(data.get("api_base", "") or "").strip()
            base_url = (base_override or cfg_base or DEFAULT_GROQ_BASE).rstrip("/")
            return api_key, base_url, f"config:{cfg_path}"

    raise GroqClientError(
        "AUTH_ERROR",
        "Missing GROQ_API_KEY. Set GROQ_API_KEY in environment or configure user-private config.json.",
    )


def build_ssl_context() -> ssl.SSLContext:
    """Build SSLContext honoring SSL_CERT_FILE and REQUESTS_CA_BUNDLE."""
    cafile = os.environ.get("SSL_CERT_FILE") or os.environ.get("REQUESTS_CA_BUNDLE")
    if cafile and Path(cafile).is_file():
        return ssl.create_default_context(cafile=cafile)
    return ssl.create_default_context()


def _parse_go_duration(text: str) -> float | None:
    s = text.strip().lower()
    if not s:
        return None
    units = {
        "ns": 1e-9,
        "us": 1e-6,
        "µs": 1e-6,
        "μs": 1e-6,
        "ms": 1e-3,
        "s": 1.0,
        "m": 60.0,
        "h": 3600.0,
    }
    pos = 0
    total = 0.0
    matched = False
    for m in _GO_DUR_PART_RE.finditer(s):
        if m.start() != pos:
            return None
        total += float(m.group(1)) * units[m.group(2)]
        pos = m.end()
        matched = True
    if matched and pos == len(s):
        return total
    return None


def parse_retry_after(headers: Mapping[str, str], body: str = "") -> float | None:
    """Parse Retry-After supporting numeric seconds, HTTP-date, and Go durations."""
    low = {k.lower(): str(v).strip() for k, v in (headers or {}).items()}
    raw = low.get("retry-after", "")
    if raw:
        # 1. Numeric seconds
        try:
            val = float(raw)
            if val >= 0:
                return val
        except ValueError:
            pass
        # 2. Go duration (e.g. '14m24s', '1h2m3.5s', '500ms')
        go_val = _parse_go_duration(raw)
        if go_val is not None:
            return go_val
        # 3. HTTP-date
        try:
            dt = parsedate_to_datetime(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            delta = (dt - datetime.now(timezone.utc)).total_seconds()
            return max(0.0, delta)
        except (TypeError, ValueError, OverflowError):
            pass

    # Fallback: check error body text ("Please try again in 14m24s").
    if body:
        m = _BODY_RETRY_RE.search(body)
        if m:
            go_val = _parse_go_duration(m.group(1))
            if go_val is not None:
                return go_val

    # Secondary fallback: x-ratelimit-reset-* Go durations.
    for hdr_name in ("x-ratelimit-reset-requests", "x-ratelimit-reset-tokens"):
        val = low.get(hdr_name, "")
        if val:
            go_val = _parse_go_duration(val)
            if go_val is not None:
                return go_val
    return None


def _sanitize_ascii_filename(path: Path) -> str:
    name = path.name
    if re.fullmatch(r"chunk_\d{4}\.wav", name):
        return name
    stem = _ASCII_SAFE_NAME_RE.sub("", path.stem) or "chunk_0000"
    suffix = path.suffix if path.suffix.isascii() else ".wav"
    if not suffix:
        suffix = ".wav"
    return f"{stem}{suffix}"


def _open_connection(
    base_url: str,
    timeout_s: int,
) -> tuple[http.client.HTTPConnection, str]:
    """Open direct or unauthenticated HTTP(S) proxy connection; reject SOCKS/auth proxies."""
    parsed = urllib.parse.urlparse(base_url)
    scheme = (parsed.scheme or "https").lower()
    if scheme not in ("http", "https"):
        raise GroqClientError("INVALID_BASE_URL", f"Unsupported GROQ_API_BASE scheme: {scheme}")
    host = parsed.hostname
    if not host:
        raise GroqClientError("INVALID_BASE_URL", f"Invalid GROQ_API_BASE: {base_url}")
    port = parsed.port or (443 if scheme == "https" else 80)
    base_path = parsed.path.rstrip("/")
    req_path = f"{base_path}{TRANSCRIPTIONS_PATH}"

    proxies = {k.lower(): v for k, v in urllib.request.getproxies().items()}
    proxy_url = ""
    if not urllib.request.proxy_bypass(host):
        proxy_url = proxies.get(scheme) or (proxies.get("https") if scheme == "https" else proxies.get("http")) or ""

    if proxy_url:
        p = urllib.parse.urlparse(proxy_url)
        pscheme = (p.scheme or "").lower()
        if pscheme.startswith("socks"):
            raise GroqClientError("UNSUPPORTED_PROXY", f"SOCKS proxies are not supported: {pscheme}")
        if p.username or p.password:
            raise GroqClientError("UNSUPPORTED_PROXY", "Authenticated HTTP proxies are not supported by http.client backend")
        if p.hostname:
            p_port = p.port or (443 if pscheme == "https" else 80)
            if scheme == "https":
                ctx = build_ssl_context()
                conn = http.client.HTTPSConnection(p.hostname, p_port, timeout=timeout_s, context=ctx)
                conn.set_tunnel(host, port)
                return conn, req_path
            conn = http.client.HTTPConnection(p.hostname, p_port, timeout=timeout_s)
            full_target = f"http://{host}:{port}{req_path}" if parsed.port else f"http://{host}{req_path}"
            return conn, full_target

    if scheme == "https":
        ctx = build_ssl_context()
        return http.client.HTTPSConnection(host, port, timeout=timeout_s, context=ctx), req_path
    return http.client.HTTPConnection(host, port, timeout=timeout_s), req_path


def _extract_ratelimit_headers(headers: list[tuple[str, str]]) -> dict[str, str]:
    kept: dict[str, str] = {}
    for k, v in headers:
        lk = k.lower()
        if lk.startswith("x-ratelimit-") or lk in ("retry-after", "x-request-id", "content-type"):
            kept[lk] = v
    return kept


def _is_cjk(ch: str) -> bool:
    return "\u4e00" <= ch <= "\u9fff" or "\u3400" <= ch <= "\u4dbf"


def normalize_language_code(raw_lang: str | None, text: str, cjk_lang_ratio: float = DEFAULT_CJK_LANG_RATIO) -> str | None:
    """Normalize Groq full language name to ISO-639-1 and apply CJK >= 15% override."""
    # Check CJK ratio over non-whitespace, non-punctuation chars.
    core_chars = [
        ch
        for ch in text
        if not ch.isspace() and not unicodedata.category(ch).startswith(("P", "S", "Z", "C"))
    ]
    if core_chars:
        cjk_count = sum(1 for ch in core_chars if _is_cjk(ch))
        if cjk_count / len(core_chars) >= cjk_lang_ratio:
            return "zh"

    if not raw_lang:
        return None
    cleaned = raw_lang.strip().lower()
    if cleaned in _LANG_NAME_TO_ISO:
        return _LANG_NAME_TO_ISO[cleaned]
    if re.fullmatch(r"[a-z]{2,3}", cleaned):
        return cleaned
    return None


def normalize_response(
    raw: dict,
    cjk_lang_ratio: float = DEFAULT_CJK_LANG_RATIO,
    ratelimit_headers: dict[str, str] | None = None,
) -> NormalizedChunk:
    """Normalize raw Groq verbose_json dict into NormalizedChunk."""
    if not isinstance(raw, dict):
        raise GroqClientError("INVALID_RESPONSE", "Groq response JSON must be an object")

    text = str(raw.get("text", "") or "")
    raw_lang = raw.get("language")
    raw_lang_str = str(raw_lang) if raw_lang is not None else None
    duration = float(raw["duration"]) if raw.get("duration") is not None else None

    x_groq = raw.get("x_groq")
    x_groq_id = None
    if isinstance(x_groq, dict) and x_groq.get("id"):
        x_groq_id = str(x_groq["id"])

    hdrs = dict(ratelimit_headers or {})
    if x_groq_id is None and hdrs.get("x-request-id"):
        x_groq_id = hdrs["x-request-id"]

    # Pure silence chunk returning empty text and empty words is valid.
    if text.strip() == "":
        return NormalizedChunk(
            text="",
            language=normalize_language_code(raw_lang_str, "", cjk_lang_ratio),
            raw_language=raw_lang_str,
            duration=duration,
            segments=[],
            words=[],
            x_groq_id=x_groq_id,
            ratelimit_headers=hdrs,
            raw=raw,
        )

    raw_words = raw.get("words")
    if not isinstance(raw_words, list) or len(raw_words) == 0:
        raise GroqClientError(
            "MISSING_WORDS_FIELD",
            "Groq response contains non-empty text but top-level 'words' is missing or empty.",
        )

    raw_segs = raw.get("segments")
    if not isinstance(raw_segs, list):
        raw_segs = []

    norm_lang = normalize_language_code(raw_lang_str, text, cjk_lang_ratio)
    return NormalizedChunk(
        text=text,
        language=norm_lang,
        raw_language=raw_lang_str,
        duration=duration,
        segments=list(raw_segs),
        words=list(raw_words),
        x_groq_id=x_groq_id,
        ratelimit_headers=hdrs,
        raw=raw,
    )


def _send_multipart_once(
    chunk_path: Path,
    api_key: str,
    base_url: str,
    language: str | None,
    prompt: str | None,
    model: str,
    timeout_s: int,
) -> tuple[int, dict[str, str], str]:
    boundary = f"----vt{uuid.uuid4().hex}"
    fields: list[tuple[str, str]] = [
        ("model", model),
        ("response_format", "verbose_json"),
        ("temperature", "0"),
        ("timestamp_granularities[]", "segment"),
        ("timestamp_granularities[]", "word"),
    ]
    if language and language.lower() != "auto":
        fields.append(("language", language))
    if prompt:
        fields.append(("prompt", prompt))

    prefix_parts: list[bytes] = []
    for k, v in fields:
        prefix_parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
                f"{v}\r\n"
            ).encode("utf-8")
        )
    ascii_filename = _sanitize_ascii_filename(chunk_path)
    prefix_parts.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{ascii_filename}"\r\n'
            f"Content-Type: audio/wav\r\n\r\n"
        ).encode("utf-8")
    )
    prefix = b"".join(prefix_parts)
    suffix = f"\r\n--{boundary}--\r\n".encode("utf-8")
    file_size = chunk_path.stat().st_size
    total_len = len(prefix) + file_size + len(suffix)

    conn, req_path = _open_connection(base_url, timeout_s)
    try:
        conn.putrequest("POST", req_path)
        conn.putheader("Authorization", f"Bearer {api_key}")
        conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
        conn.putheader("Content-Length", str(total_len))
        conn.putheader("Accept", "application/json")
        conn.endheaders()
        conn.send(prefix)
        with chunk_path.open("rb") as fh:
            while True:
                blk = fh.read(STREAM_CHUNK_BYTES)
                if not blk:
                    break
                conn.send(blk)
        conn.send(suffix)
        resp = conn.getresponse()
        status = resp.status
        body = resp.read().decode("utf-8", errors="replace")
        headers = _extract_ratelimit_headers(resp.getheaders())
        return status, headers, body
    finally:
        conn.close()


def _is_quota_exhausted_body(body: str) -> bool:
    low = body.lower()
    return any(hint in low for hint in _QUOTA_EXHAUSTED_HINTS)


def transcribe_chunk(
    chunk_path: Path,
    creds: tuple[str, str, str],
    language: str | None = None,
    prompt: str | None = None,
    model: str = DEFAULT_MODEL,
    timeout_s: int = 180,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
    cjk_lang_ratio: float = DEFAULT_CJK_LANG_RATIO,
) -> NormalizedChunk:
    """Stream one WAV chunk to Groq and classify errors with bounded retry."""
    api_key, base_url, _ = creds
    p = Path(chunk_path)
    total_wait = 0.0
    attempt = 0

    while True:
        try:
            status, headers, body = _send_multipart_once(
                p, api_key, base_url, language, prompt, model, timeout_s
            )
        except GroqClientError:
            raise
        except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
            if attempt >= MAX_RETRIES:
                raise GroqClientError(
                    "NETWORK_ERROR",
                    redact_secret(f"Network error after {attempt + 1} attempts: {exc}", api_key),
                ) from exc
            wait = min(15.0, (2.0 ** attempt) + random.uniform(0.0, 0.5))
            if total_wait + wait > MAX_TOTAL_WAIT_S:
                raise GroqClientError(
                    "NETWORK_ERROR",
                    redact_secret(f"Network retry wait budget exceeded: {exc}", api_key),
                ) from exc
            sleep_fn(wait)
            total_wait += wait
            attempt += 1
            continue

        if status == 200:
            try:
                raw = json.loads(body)
            except json.JSONDecodeError as exc:
                raise GroqClientError(
                    "INVALID_RESPONSE",
                    redact_secret(f"Invalid JSON returned by Groq: {exc}", api_key),
                    status=200,
                    headers=headers,
                ) from exc
            return normalize_response(raw, cjk_lang_ratio=cjk_lang_ratio, ratelimit_headers=headers)

        if 300 <= status < 400:
            raise GroqClientError(
                "REDIRECT_REJECTED",
                f"Refusing to follow HTTP {status} redirect from {base_url}.",
                status=status,
                headers=headers,
            )

        safe_body = redact_secret(body[:400], api_key)
        if status in (401, 403):
            msg = f"Groq authentication failed (HTTP {status}): {safe_body}"
            has_bad_wrap = (
                api_key[0] in "<>\"'"
                or api_key[-1] in "<>\"'"
                or any(ch.isspace() or not ch.isascii() for ch in api_key)
            )
            if has_bad_wrap:
                msg += (
                    " Hint: key contains surrounding brackets, quotes, whitespace, or non-ASCII "
                    "placeholder text; remove <> / extra quotes and re-save."
                )
            raise GroqClientError(
                "AUTH_ERROR",
                msg,
                status=status,
                headers=headers,
            )

        if status == 413:
            raise GroqClientError(
                "PAYLOAD_TOO_LARGE_413",
                f"Groq rejected payload as too large (HTTP 413): {safe_body}",
                status=status,
                headers=headers,
            )

        if status == 429:
            retry_s = parse_retry_after(headers, body)
            if (retry_s is not None and retry_s > SHORT_RETRY_MAX_S) or _is_quota_exhausted_body(body):
                raise GroqClientError(
                    "QUOTA_EXHAUSTED",
                    f"Groq rate limit / quota exhausted (HTTP 429, retry_after={retry_s}): {safe_body}",
                    status=429,
                    retry_after_s=retry_s,
                    headers=headers,
                )
            if attempt >= MAX_RETRIES:
                raise GroqClientError(
                    "RATE_LIMIT_EXHAUSTED",
                    f"Groq HTTP 429 persisted after {MAX_RETRIES} retries: {safe_body}",
                    status=429,
                    retry_after_s=retry_s,
                    headers=headers,
                )
            wait = retry_s if retry_s is not None else ((2.0 ** attempt) + random.uniform(0.1, 0.8))
            wait = max(0.05, wait)
            if total_wait + wait > MAX_TOTAL_WAIT_S:
                raise GroqClientError(
                    "QUOTA_EXHAUSTED",
                    f"Groq HTTP 429 wait ({wait:.1f}s) exceeds retry budget ({MAX_TOTAL_WAIT_S:.0f}s): {safe_body}",
                    status=429,
                    retry_after_s=wait,
                    headers=headers,
                )
            sleep_fn(wait)
            total_wait += wait
            attempt += 1
            continue

        if 500 <= status < 600:
            if attempt >= MAX_RETRIES:
                raise GroqClientError(
                    "SERVER_5XX",
                    f"Groq server error HTTP {status} after {MAX_RETRIES} retries: {safe_body}",
                    status=status,
                    headers=headers,
                )
            wait = min(15.0, (2.0 ** attempt) + random.uniform(0.1, 0.6))
            if total_wait + wait > MAX_TOTAL_WAIT_S:
                raise GroqClientError(
                    "SERVER_5XX",
                    f"Groq server error HTTP {status} wait budget exceeded: {safe_body}",
                    status=status,
                    headers=headers,
                )
            sleep_fn(wait)
            total_wait += wait
            attempt += 1
            continue

        raise GroqClientError(
            f"HTTP_{status}",
            f"Groq API returned HTTP {status}: {safe_body}",
            status=status,
            headers=headers,
        )
