"""Fixed-destination TCP relay for the internal SUT network.

This process runs in a trusted, isolated relay container and only connects to
the host gateway port supplied by the adapter. It is not an HTTP proxy and has
no arbitrary destination configuration beyond that one upstream endpoint.
"""

from __future__ import annotations

import asyncio
import os

HOST = os.environ["AI_EVAL_GATEWAY_HOST"]
PORT = int(os.environ["AI_EVAL_GATEWAY_PORT"])
LISTEN_PORT = int(os.environ.get("AI_EVAL_RELAY_PORT", "18080"))


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        writer.close()


async def _handle(client_reader, client_writer) -> None:
    try:
        upstream_reader, upstream_writer = await asyncio.open_connection(HOST, PORT)
    except Exception:
        client_writer.close()
        return
    await asyncio.gather(
        _pipe(client_reader, upstream_writer),
        _pipe(upstream_reader, client_writer),
        return_exceptions=True,
    )


async def main() -> None:
    server = await asyncio.start_server(_handle, "0.0.0.0", LISTEN_PORT)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
