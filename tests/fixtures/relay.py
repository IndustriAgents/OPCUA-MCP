"""A loopback TCP relay that can take an OPC UA endpoint away and give it back.

Closing the relay is a network outage, not a server restart: the server behind
it keeps running, with its state, and can change while the MCP server cannot
reach it. The port stays the same across a close and a reopen, so an MCP server
pointed at the relay finds the endpoint again where it left it.

Used by the alarm outage test in `e2e/test_resilience_e2e.py` and by the
AssetOpsBench experiment in `experiments/assetopsbench`. Python 3.10 compatible.
"""

from __future__ import annotations

import asyncio

HOST = "127.0.0.1"


class Relay:
    """Forward `port` to `target` on loopback while open; refuse connections while closed.

    With `port=0` the first `open()` picks a free port and keeps it for later
    reopens.
    """

    def __init__(self, target: int, port: int = 0) -> None:
        self.target = target
        self.port = port
        self._server: asyncio.AbstractServer | None = None
        self._writers: set[asyncio.StreamWriter] = set()

    async def open(self) -> None:
        self._server = await asyncio.start_server(self._forward, HOST, self.port)
        self.port = self._server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        """Stop listening and drop every connection, as a cut link would."""
        if self._server is None:
            return
        self._server.close()
        for writer in tuple(self._writers):
            writer.transport.abort()
        await self._server.wait_closed()
        self._server = None

    async def _forward(self, reader, writer) -> None:
        self._writers.add(writer)
        upstream_writer = None
        try:
            upstream, upstream_writer = await asyncio.open_connection(HOST, self.target)
            self._writers.add(upstream_writer)
            pumps = [
                asyncio.ensure_future(_pump(reader, upstream_writer)),
                asyncio.ensure_future(_pump(upstream, writer)),
            ]
            # Either direction ending ends the connection.
            _, pending = await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
            for pump in pending:
                pump.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        except OSError:
            pass
        finally:
            for side in (writer, upstream_writer):
                if side is not None:
                    self._writers.discard(side)
                    side.transport.abort()


async def _pump(reader, writer) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
