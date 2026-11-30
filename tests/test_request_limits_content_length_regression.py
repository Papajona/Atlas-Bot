"""Regression coverage for malformed and pathological webhook Content-Length headers."""
import asyncio

import pytest
from fastapi import HTTPException

from app.request_limits import read_limited_body


class _Request:
    def __init__(self, content_length: str):
        self.headers = {"content-length": content_length}
        self.stream_read = False

    async def stream(self):
        self.stream_read = True
        yield b""


@pytest.mark.parametrize(
    "content_length, expected_status",
    [
        ("9" * 5000, 400),
        ("2097153", 413),
    ],
)
def test_pathological_or_oversized_content_length_is_rejected_without_server_error(
    content_length, expected_status
):
    request = _Request(content_length)

    with pytest.raises(HTTPException) as exc:
        asyncio.run(read_limited_body(request, max_bytes=2_097_152))

    assert exc.value.status_code == expected_status
    assert request.stream_read is False
