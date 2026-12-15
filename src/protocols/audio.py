"""MIME names shared by OpenAI audio inputs and inline media bridges."""

from __future__ import annotations

from typing import Any


_FORMAT_MIME = {
    "wav": "audio/wav",
    "x-wav": "audio/wav",
    "wave": "audio/wav",
    "vnd.wave": "audio/wav",
    "mp3": "audio/mpeg",
    "mpeg": "audio/mpeg",
    "m4a": "audio/mp4",
    "x-m4a": "audio/mp4",
    "mp4": "audio/mp4",
    "webm": "audio/webm",
    "ogg": "audio/ogg",
    "opus": "audio/ogg",
    "flac": "audio/flac",
    "aac": "audio/aac",
    "pcm": "audio/pcm",
    "pcm16": "audio/pcm",
}
AUDIO_MIME_ALIASES = {
    "audio/x-wav": "audio/wav",
    "audio/wave": "audio/wav",
    "audio/vnd.wave": "audio/wav",
    "audio/mp3": "audio/mpeg",
    "audio/m4a": "audio/mp4",
    "audio/x-m4a": "audio/mp4",
}


def canonical_audio_mime(raw_format: Any) -> str:
    fmt = str(raw_format or "").strip().lower()
    if not fmt:
        return "audio/wav"
    if fmt.startswith("audio/"):
        return AUDIO_MIME_ALIASES.get(fmt, fmt)
    return _FORMAT_MIME.get(fmt, f"audio/{fmt}")


_GEMINI_AUDIO_TYPES = frozenset({
    "audio/wav", "audio/mpeg", "audio/aac", "audio/flac", "audio/ogg", "audio/aiff",
    "audio/mp4", "audio/webm",
})


def gemini_audio_source(part: dict[str, Any]) -> tuple[str, str, int] | None:
    """Return MIME, original string and data offset without copying audio during routing."""
    source = part.get("input_audio", part)
    if not isinstance(source, dict) or part.get("file_id") is not None or source.get("file_id") is not None:
        return None
    url = part.get("audio_url") or source.get("audio_url")
    data = source.get("data")
    if url and data:
        return None
    raw = url or data
    if not isinstance(raw, str) or not raw.strip():
        return None
    raw = raw.strip()
    offset = 0
    if raw[:5].lower() == "data:":
        comma = raw.find(",", 5, 128)
        if comma < 0 or comma + 1 == len(raw):
            return None
        mime, _, encoding = raw[5:comma].lower().partition(";")
        if not mime.startswith("audio/") or encoding != "base64":
            return None
        offset = comma + 1
    elif url:
        return None
    else:
        mime = source.get("format") or source.get("mime_type") or source.get("mimeType")
    mime = canonical_audio_mime(mime)
    return (mime, raw, offset) if mime in _GEMINI_AUDIO_TYPES else None
