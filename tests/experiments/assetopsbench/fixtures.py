"""Loopback simulator lifecycle and fault fixture for the alarm experiment."""

import asyncio
import os
import socket
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from urllib.parse import urlsplit

from asyncua import Client

HOST = "127.0.0.1"


class DependencyUnavailable(RuntimeError):
    """The configured simulator, runtime, or model is unavailable."""


class FixtureInvalid(RuntimeError):
    """The simulator did not produce the requested synthetic ground truth."""


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def available_port():
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


class SimulatorConnection:
    """A local TCP relay that can cut the MCP path while the mock keeps running."""

    def __init__(self, simulator_port):
        self.simulator_port = simulator_port
        self.port = 0
        self.server = None
        self.writers = set()

    async def open(self):
        self.server = await asyncio.start_server(self.forward, HOST, self.port)
        self.port = self.server.sockets[0].getsockname()[1]

    async def close(self):
        self.server.close()
        for writer in tuple(self.writers):
            writer.transport.abort()
        await self.server.wait_closed()

    async def forward(self, incoming, incoming_writer):
        self.writers.add(incoming_writer)
        try:
            outgoing, outgoing_writer = await asyncio.open_connection(HOST, self.simulator_port)
            self.writers.add(outgoing_writer)
            try:
                # Close both sides as soon as either forwarding direction ends.
                async with asyncio.TaskGroup() as transfers:

                    def abort_pair(_task):
                        incoming_writer.transport.abort()
                        outgoing_writer.transport.abort()

                    transfers.create_task(self.copy(incoming, outgoing_writer)).add_done_callback(
                        abort_pair
                    )
                    transfers.create_task(self.copy(outgoing, incoming_writer)).add_done_callback(
                        abort_pair
                    )
            finally:
                self.writers.discard(outgoing_writer)
                outgoing_writer.close()
        finally:
            self.writers.discard(incoming_writer)
            incoming_writer.close()

    @staticmethod
    async def copy(reader, writer):
        with suppress(ConnectionError):
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()


@asynccontextmanager
async def run_simulator(repo, log):
    port = available_port()
    try:
        process = await asyncio.create_subprocess_exec(
            "node",
            "server.mjs",
            cwd=repo / "packages/mock-server-alarms",
            env={**os.environ, "ALARM_MOCK_PORT": str(port)},
            stdout=log,
            stderr=log,
        )
    except FileNotFoundError as error:
        raise DependencyUnavailable("Node.js is required by the bundled simulator") from error
    try:
        for _ in range(150):
            if process.returncode is not None:
                raise DependencyUnavailable(
                    f"Bundled simulator exited with code {process.returncode}. See runtime.log."
                )
            try:
                _, writer = await asyncio.open_connection(HOST, port)
            except OSError:
                await asyncio.sleep(0.1)
            else:
                writer.close()
                await writer.wait_closed()
                break
        else:
            raise DependencyUnavailable("Bundled simulator did not open its TCP port")
        yield port
    finally:
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 4)
            except TimeoutError:
                process.kill()
                await process.wait()


class AlarmFixture:
    """Control synthetic state outside the agent's read-only MCP session."""

    def __init__(self, client, config):
        self.config = config
        self.signal = client.get_node(config["signal_node"])
        self.condition = client.get_node(config["condition_id"])
        self.active = None
        self.retain = None
        self.maintenance = None
        self.saved_value = None

    async def setup(self):
        self.active = await self.condition.get_child(["0:ActiveState", "0:Id"])
        self.retain = await self.condition.get_child("0:Retain")
        await self.wait_for_state(True)

    async def wait_for_state(self, expected):
        try:
            async with asyncio.timeout(6):
                while await self.active.read_value() is not expected:
                    await asyncio.sleep(0.1)
        except TimeoutError as error:
            raise FixtureInvalid(f"Simulator did not settle to active={expected}") from error

    async def snapshot(self):
        reading = await self.signal.read_data_value()
        return {
            "active": await self.active.read_value(),
            "retain": await self.retain.read_value(),
            "reading": {
                "value": reading.Value.Value,
                "status": reading.StatusCode.name,
                "source_timestamp": (
                    reading.SourceTimestamp.isoformat() if reading.SourceTimestamp else None
                ),
            },
        }

    async def stop_holding(self):
        if self.maintenance:
            self.maintenance.cancel()
            with suppress(asyncio.CancelledError):
                await self.maintenance
            self.maintenance = None

    async def set_phase(self, phase):
        await self.stop_holding()
        value = self.config["values"][phase]
        await self.signal.write_value(float(value))
        if self.active is None:
            self.active = await self.condition.get_child(["0:ActiveState", "0:Id"])
            self.retain = await self.condition.get_child("0:Retain")
        await self.wait_for_state(phase != "cleared")
        if "hold_deadband" in self.config:
            self.maintenance = asyncio.create_task(self.hold(value))
        return value

    async def hold(self, target):
        deadband = self.config.get("hold_deadband", 2)
        while True:
            await asyncio.sleep(0.5)
            if abs(await self.signal.read_value() - target) >= deadband:
                await self.signal.write_value(float(target))

    async def restore(self):
        try:
            await self.stop_holding()
        finally:
            if self.saved_value is not None:
                await self.signal.write_value(self.saved_value)


def endpoint(port, path):
    return f"opc.tcp://{HOST}:{port}{path}"


@asynccontextmanager
async def simulator_client(url):
    control = Client(url, timeout=5)
    try:
        await control.connect()
    except (OSError, TimeoutError) as error:
        raise DependencyUnavailable(f"Cannot connect to simulator at {url}: {error}") from error
    try:
        yield control
    finally:
        await control.disconnect()


@asynccontextmanager
async def open_fixture(repo, log, name, config):
    if name == "bundled":
        async with (
            run_simulator(repo, log) as port,
            simulator_client(endpoint(port, config["path"])) as control,
        ):
            fixture = AlarmFixture(control, config)
            await fixture.setup()
            yield port, config["path"], fixture
        return
    url = urlsplit(config["endpoint"])
    if url.scheme != "opc.tcp" or url.hostname not in {"127.0.0.1", "localhost"} or not url.port:
        raise ValueError("The Prosys fixture requires a loopback opc.tcp endpoint with a port")
    async with simulator_client(endpoint(url.port, url.path)) as control:
        fixture = AlarmFixture(control, config)
        fixture.saved_value = await fixture.signal.read_value()
        try:
            await fixture.set_phase("initial")
            yield url.port, url.path, fixture
        finally:
            await fixture.restore()
