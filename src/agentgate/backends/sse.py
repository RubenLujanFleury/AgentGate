"""Server-sent events: the data payload of each `data:` line in an upstream stream."""

from collections.abc import AsyncGenerator, AsyncIterable


async def sse_data(chunks: AsyncIterable[bytes]) -> AsyncGenerator[bytes, None]:
    """Yield each `data:` payload. Other SSE lines carry nothing the adapters use.

    Splits on b"\\n" only. httpx's aiter_lines also splits on U+2028 and U+0085,
    which JSON text may hold.
    """
    buffer = b""
    async for chunk in chunks:
        *lines, buffer = (buffer + chunk).split(b"\n")
        for line in lines:
            if line.startswith(b"data:"):
                yield line.removeprefix(b"data:")
