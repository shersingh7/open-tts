"""Stream framing and request validation."""

from __future__ import annotations

import json
import struct
from typing import Any, Dict, List, Optional, Tuple, Union

from .config import MAX_BATCH_TEXTS, MAX_BATCH_TOTAL_CHARS, MAX_TEXT_LENGTH, AudioFormat
from .errors import ErrorCode, http_exception
from .text import normalize_text


def validate_text(text: str, *, field: str = "text") -> str:
    raw = text if text is not None else ""
    if len(raw) > MAX_TEXT_LENGTH:
        raise http_exception(
            400,
            ErrorCode.VALIDATION,
            f"{field} exceeds maximum length of {MAX_TEXT_LENGTH}; partition text and use /v1/synthesize-stream-batch",
        )
    cleaned = normalize_text(raw)
    if not cleaned:
        raise http_exception(400, ErrorCode.VALIDATION, f"{field} must not be empty")
    if len(cleaned) > MAX_TEXT_LENGTH:
        raise http_exception(
            400,
            ErrorCode.VALIDATION,
            f"{field} exceeds maximum length of {MAX_TEXT_LENGTH}; partition text and use /v1/synthesize-stream-batch",
        )
    return cleaned


def validate_batch(texts: List[str]) -> List[str]:
    if not texts:
        raise http_exception(400, ErrorCode.VALIDATION, "texts must not be empty")
    if len(texts) > MAX_BATCH_TEXTS:
        raise http_exception(
            400,
            ErrorCode.BATCH_TOO_LARGE,
            f"Maximum {MAX_BATCH_TEXTS} texts per batch",
        )
    if sum(len(t) for t in texts) > MAX_BATCH_TOTAL_CHARS:
        raise http_exception(400, ErrorCode.BATCH_TOO_LARGE, "Raw batch text exceeds aggregate character limit")
    cleaned = [validate_text(t, field=f"texts[{i}]") for i, t in enumerate(texts)]
    total = sum(len(t) for t in cleaned)
    if total > MAX_BATCH_TOTAL_CHARS:
        raise http_exception(
            400,
            ErrorCode.BATCH_TOO_LARGE,
            f"Total batch character count {total} exceeds {MAX_BATCH_TOTAL_CHARS}",
        )
    return cleaned


def parse_audio_format(value: str) -> AudioFormat:
    try:
        return AudioFormat.from_value(value)
    except ValueError as exc:
        raise http_exception(400, ErrorCode.FORMAT_UNSUPPORTED, str(exc))


def pack_frame(header: Dict[str, Any], audio: Union[bytes, memoryview] = b"") -> bytes:
    hdr = json.dumps(header, separators=(",", ":")).encode("utf-8")
    return b"".join((struct.pack("<I", len(hdr)), hdr, struct.pack("<I", len(audio)), audio))


MAX_FRAME_HEADER_BYTES = 64 * 1024
MAX_FRAME_AUDIO_BYTES = 64 * 1024 * 1024


def _frame_bounds(buffer: bytes, offset: int) -> Optional[Tuple[int, int]]:
    """Return (end of JSON, end of frame), or None for incomplete input."""
    if len(buffer) - offset < 8:
        return None
    hdr_len = struct.unpack_from("<I", buffer, offset)[0]
    if hdr_len > MAX_FRAME_HEADER_BYTES:
        raise ValueError("Stream frame header is too large")
    hdr_end = offset + 4 + hdr_len
    if hdr_end + 4 > len(buffer):
        return None
    audio_len = struct.unpack_from("<I", buffer, hdr_end)[0]
    if audio_len > MAX_FRAME_AUDIO_BYTES:
        raise ValueError("Stream frame audio is too large")
    end = hdr_end + 4 + audio_len
    return (hdr_end, end) if end <= len(buffer) else None


def relay_frame(raw: bytes, version: int, sequence: int) -> Tuple[bytes, bool]:
    """Inspect one producer frame. V1 reuses it; V2 copies its WAV only into final output."""
    bounds = _frame_bounds(raw, 0)
    if bounds is None or bounds[1] != len(raw):
        raise ValueError("Expected one complete internal frame")
    hdr_end, end = bounds
    header = json.loads(raw[4:hdr_end].decode("utf-8"))
    if not isinstance(header, dict):
        raise ValueError("Expected an object frame header")
    failed = bool(header.get("error"))
    if version == 1:
        return raw, failed
    header.update(protocol_version=2, sequence=sequence)
    return pack_frame(header, memoryview(raw)[hdr_end + 4:end]), failed


def unpack_frames(buffer: bytes) -> Tuple[List[Tuple[Dict[str, Any], bytes]], bytes]:
    """Parse as many complete frames as possible from buffer."""
    frames: List[Tuple[Dict[str, Any], bytes]] = []
    offset = 0
    while (bounds := _frame_bounds(buffer, offset)) is not None:
        hdr_end, end = bounds
        hdr = json.loads(buffer[offset + 4:hdr_end].decode("utf-8"))
        audio = buffer[hdr_end + 4:end]
        frames.append((hdr, audio))
        offset = end
    return frames, buffer[offset:]


def terminal_frame() -> bytes:
    return pack_frame({"done": True})