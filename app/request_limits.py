"""Bound request-body reads for endpoints with stricter payload limits."""
from __future__ import annotations

from fastapi import HTTPException


async def read_limited_body(request, max_bytes: int) -> bytes:
    """Read a request incrementally and stop as soon as its byte limit is exceeded.

    Content-Length is an early-rejection hint only; the streamed byte count is
    authoritative for missing, understated, or chunked request bodies.
    """
    if max_bytes < 0:
        raise ValueError("max_bytes must be non-negative")

    declared_length = request.headers.get("content-length")
    if declared_length is not None:
        if not declared_length.isascii() or not declared_length.isdecimal():
            raise HTTPException(400, "Invalid Content-Length")
        # Compare canonical decimal strings before conversion so an attacker-
        # sized integer cannot trigger Python's digit-limit ValueError (or costly
        # big-integer conversion). Leading zeroes remain semantically valid.
        normalized_length = declared_length.lstrip("0") or "0"
        maximum_length = str(max_bytes)
        if (
            len(normalized_length) > len(maximum_length)
            or (
                len(normalized_length) == len(maximum_length)
                and normalized_length > maximum_length
            )
        ):
            raise HTTPException(413, "Webhook payload too large")

    body = bytearray()
    async for chunk in request.stream():
        if len(chunk) > max_bytes - len(body):
            raise HTTPException(413, "Webhook payload too large")
        body.extend(chunk)
    return bytes(body)
